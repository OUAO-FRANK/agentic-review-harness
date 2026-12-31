import unittest
from unittest.mock import Mock

from evoagent.publication import build_review_payload, filter_unpublished, prepare_review, publication_markers


REPORT = {
    "summary": "Two findings",
    "findings": [
        {"path": "src/app.py", "line": 8, "rule_id": "AUTH", "severity": "high",
         "title": "Missing authorization", "explanation": "The handler skips the check.",
         "evidence": "dispatch(request)", "fix": "authorize(request)"},
        {"path": "src/old.py", "line": 2, "rule_id": "AUTH", "severity": "low",
         "title": "Unavailable line", "explanation": "Line is not in the diff.",
         "evidence": "", "fix": ""},
    ],
}


class PublicationTests(unittest.TestCase):
    def test_review_payload_contains_anchored_comments_and_identity(self):
        payload = build_review_payload(REPORT, commit_id="abc", changed_lines={("src/app.py", 8)})
        self.assertEqual("COMMENT", payload["event"])
        self.assertEqual("abc", payload["commit_id"])
        self.assertEqual("src/app.py", payload["comments"][0]["path"])
        self.assertEqual(8, payload["comments"][0]["line"])
        self.assertIn("agentic-review:finding:", payload["comments"][0]["body"])
        self.assertEqual(1, len(payload["summary_findings"]))

    def test_fingerprints_suppress_repeated_findings_and_fixes(self):
        comments = build_review_payload(REPORT, "abc", {("src/app.py", 8)})["comments"]
        existing = [comments[0]["body"]]
        self.assertEqual([], filter_unpublished(comments, existing))

    def test_optional_cwe_and_empty_fixes_do_not_merge_distinct_findings(self):
        findings = [
            dict(REPORT["findings"][0], cwe=None, line=line, fix="")
            for line in (8, 9)
        ]
        comments = build_review_payload(
            {"findings": findings}, "abc", {("src/app.py", 8), ("src/app.py", 9)}
        )["comments"]
        self.assertEqual([comments[1]], filter_unpublished(comments, [comments[0]]))

    def test_summary_fallback_displays_the_actual_finding(self):
        payload = build_review_payload(REPORT, "abc", {("src/app.py", 8)})
        self.assertIn("Unavailable line", payload["body"])
        self.assertIn("Line is not in the diff.", payload["body"])
        self.assertNotIn("agentic-review:fix:", payload["body"])

    def test_publication_pins_the_diff_and_skips_a_replayed_batch(self):
        client = Mock()
        revision = {"head": {"sha": "b" * 40}, "base": {"sha": "a" * 40}}
        client.get_pull_request.return_value = revision
        diff = "--- a/src/app.py\n+++ b/src/app.py\n@@ -8 +8 @@\n-old\n+dispatch(request)\n"
        client.fetch_diff.return_value = diff
        comment = build_review_payload(REPORT, "b" * 40, {("src/app.py", 8)})["comments"][0]
        client.list_review_comments.side_effect = [[], [comment]]
        sent = prepare_review(client, "org/repo", 7, REPORT, diff)
        self.assertIsNone(prepare_review(client, "org/repo", 7, REPORT, diff, publication_markers(sent)))
        self.assertEqual({"body", "comments", "commit_id", "event", "summary_findings"}, set(sent))
        self.assertEqual("b" * 40, sent["commit_id"])
        self.assertEqual([comment], sent["comments"])

    def test_duplicate_inline_comment_does_not_hide_new_summary_findings(self):
        client = Mock()
        client.get_pull_request.return_value = {"base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
        diff = "--- a/src/app.py\n+++ b/src/app.py\n@@ -8 +8 @@\n-old\n+dispatch(request)\n"
        client.fetch_diff.return_value = diff
        client.list_review_comments.return_value = []
        original = dict(REPORT, findings=REPORT["findings"][:1])
        sent = prepare_review(client, "org/repo", 7, original, diff)
        client.list_review_comments.return_value = sent["comments"]
        confirmed = set(publication_markers(sent))
        new = prepare_review(client, "org/repo", 7, REPORT, diff, confirmed)
        self.assertIsNotNone(new)
        self.assertFalse(new["comments"])
        self.assertIn("Unavailable line", new["body"])
        confirmed.update(publication_markers(new))
        self.assertIsNone(prepare_review(client, "org/repo", 7, REPORT, diff, confirmed))
        extra = dict(REPORT["findings"][1], line=7, title="Later problem")
        third = dict(REPORT, findings=[*REPORT["findings"], extra])
        latest = prepare_review(client, "org/repo", 7, third, diff, confirmed)
        self.assertIn("Later problem", latest["body"])
        self.assertNotIn("Unavailable line", latest["body"])

    def test_changed_head_or_diff_skips_publication(self):
        client = Mock()
        revision = {"head": {"sha": "b" * 40}, "base": {"sha": "a" * 40}}
        new_revision = dict(revision, head={"sha": "c" * 40})
        client.get_pull_request.side_effect = [revision, new_revision]
        client.fetch_diff.return_value = "reviewed diff"
        self.assertIsNone(prepare_review(client, "org/repo", 7, REPORT, "reviewed diff"))

    def test_incremental_review_only_anchors_lines_visible_in_the_pr_diff(self):
        client = Mock()
        client.get_pull_request.return_value = {"base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
        client.list_review_comments.return_value = []
        diff = "--- a/src/app.py\n+++ b/src/app.py\n@@ -8 +8 @@\n-old\n+dispatch(request)\n"
        client.fetch_diff.return_value = "--- a/src/app.py\n+++ b/src/app.py\n@@ -8 +8 @@\n-old\n+different_line\n"
        report = dict(REPORT, collaboration={"review_scope": {
            "mode": "incremental", "base_sha": "a" * 40, "head_sha": "b" * 40,
            "anchor_sha": "c" * 40,
        }})
        payload = prepare_review(client, "org/repo", 7, report, diff)
        self.assertEqual([], payload["comments"])
        self.assertIn("Missing authorization", payload["body"])
        client.fetch_diff.return_value = diff
        payload = prepare_review(client, "org/repo", 7, report, diff)
        self.assertEqual([8], [item["line"] for item in payload["comments"]])


if __name__ == "__main__":
    unittest.main()
