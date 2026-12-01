import unittest

from evoagent.publication import build_review_payload, filter_unpublished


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


if __name__ == "__main__":
    unittest.main()
