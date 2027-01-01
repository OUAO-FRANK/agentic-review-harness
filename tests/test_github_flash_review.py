"""Exercise the privileged boundary without GitHub credentials or an inference provider."""
import hashlib
from contextlib import redirect_stdout
from io import StringIO
from unittest import TestCase
from unittest.mock import Mock

from diffledger.github_review import ReviewError, review_pull_request
from evoagent.github import GitHubClient

REPO = "owner/review"
HEAD, BASE = "a" * 40, "b" * 40
DIFF = "diff --git a/bill.py b/bill.py\n--- a/bill.py\n+++ b/bill.py\n@@ -1 +1 @@\n-old\n+new\n"


def pull():
    return {
        "state": "open", "draft": False, "number": 9, "author_association": "OWNER",
        "base": {"repo": {"full_name": REPO}, "ref": "main", "sha": BASE},
        "head": {"repo": {"full_name": REPO}, "sha": HEAD},
        "user": {"type": "User"}, "changed_files": 1, "additions": 1, "deletions": 1,
        "diff_url": "https://invalid.example/never-use-this",
    }


def report():
    return {
        "execution": {
            "revision": {"base_sha": BASE, "head_sha": HEAD, "diff_sha256": hashlib.sha256(DIFF.encode()).hexdigest()},
            "coverage": {"status": "complete", "reviewed": 1, "total": 1, "excluded": 0},
            "llm_calls": 2, "failed_model_calls": 0, "total_tokens": 430,
        },
        "findings": [{
            "path": "bill.py", "line": 1, "explanation": "bad @mention ![img](https://invalid.example)",
            "title": "Bad value", "evidence": "do-not-quote-secret", "fix": "Reject it",
            "severity": "high", "rule_id": "R1",
        }],
    }


class ReviewTest(TestCase):
    def setUp(self):
        self.log = self.enterContext(redirect_stdout(StringIO()))
        self.client = Mock(spec=GitHubClient)
        self.client.get_pull_request.return_value = pull()
        self.client.fetch_diff.return_value = DIFF
        self.client.compare_commits.return_value = {"merge_base_commit": {"sha": BASE}}

        def source(repo, path, ref, **options):
            if path != "bill.py":
                raise FileNotFoundError
            return dict(path=path, type="file", decoded_content="old\n" if ref == BASE else "new\n")

        self.client.get_file.side_effect = source
        self.client.list_reviews.return_value = []
        self.engine = Mock(return_value=report())
        self.client.create_review.side_effect = self.post

    def post(self, repo, num, payload):
        receipt = {"id": 90, "commit_id": payload["commit_id"], "state": "COMMENTED",
                   "body": payload["body"], "user": {"login": "github-actions[bot]", "id": 41898282}}
        self.client.list_reviews.return_value.append(receipt)
        return receipt

    def run_review(self):
        return review_pull_request(self.client, REPO, 9, HEAD, "test-only", self.engine)

    def python_change(self, *, mismatch=False, deletion=False):
        before = "def first(rows):\n    if not rows: return None\n    return rows[0]\n"
        after = before.replace("    if not rows: return None\n", "" if deletion else "    items = rows\n")
        caller = "from bill import first\nvalue = first([])  # private caller context\n"
        diff = "--- a/bill.py\n+++ b/bill.py\n@@ -1,3 +1," + ("2" if deletion else "3") + " @@\n"
        diff += " def first(rows):\n-    if not rows: return None\n"
        diff += ("" if deletion else "+    items = rows\n") + "     return rows[0]\n"

        def read(repo, path, ref, **options):
            self.assertEqual(REPO, repo)
            self.assertIn(ref, (BASE, HEAD))
            if path == "bill.py":
                text = before if ref == BASE or mismatch else after
            elif path == "main.py":
                text = caller
            else:
                raise FileNotFoundError
            return dict(path=path, type="file", decoded_content=text)

        self.client.compare_commits.return_value = {"merge_base_commit": {"sha": BASE}}
        self.client.get_file.side_effect = read
        self.client.fetch_diff.return_value = diff
        self.client.get_pull_request.return_value["additions"] = int(not deletion)
        self.engine.return_value["execution"]["revision"]["diff_sha256"] = hashlib.sha256(diff.encode()).hexdigest()
        self.engine.return_value["findings"] = []
        return diff

    def test_independent_source_search_recovers_a_missed_regression_without_exporting_sources(self):
        diff = self.python_change()
        self.assertEqual("published", self.run_review())
        self.engine.assert_called_once_with(REPO, 9, diff, BASE, HEAD, "test-only")
        payload = self.client.create_review.call_args.args[-1]
        note, = payload["comments"]
        self.assertEqual(("bill.py", 2), (note["path"], note["line"]))
        self.assertIn("IndexError", note["body"])
        self.assertIn("main.py:2", note["body"])
        self.assertNotIn("private caller context", str(payload))
        self.assertNotIn("first([])", str(payload))

    def test_no_paid_pass_needed_for_a_proven_deleted_guard(self):
        self.python_change(deletion=True)
        self.assertEqual("published", self.run_review())
        self.engine.assert_not_called()
        payload = self.client.create_review.call_args.args[-1]
        self.assertIn("IndexError", payload["body"])
        self.assertIn("bill.py:2", payload["body"])
        self.assertEqual([], payload["comments"])

    def test_deleted_guard_review_is_bound_to_the_requested_revision(self):
        from diffledger.github_review import _review

        diff = self.python_change(deletion=True)
        report = _review(self.client, self.engine, REPO, 9, diff, (BASE, HEAD), "test-only")
        self.assertEqual(dict(base_sha=BASE, head_sha=HEAD, diff_sha256=hashlib.sha256(diff.encode()).hexdigest()),
                         report["execution"]["revision"])

    def test_mismatched_source_is_never_used_as_a_behavior_witness(self):
        self.python_change(mismatch=True)
        self.assertEqual("published", self.run_review())
        payload = self.client.create_review.call_args.args[-1]
        self.assertIn("源码核验", payload["body"])
        self.assertNotIn("未发现", payload["body"])
        self.assertEqual([], payload["comments"])

    def test_provider_outage_publishes_only_scoped_static_evidence(self):
        from diffledger.flash_review import FlashUnavailable

        self.python_change()
        self.engine.side_effect = FlashUnavailable("HTTP 402")
        self.assertEqual("published", self.run_review())
        self.assertIn("::warning::Flash unavailable (HTTP 402).", self.log.getvalue())
        payload = self.client.create_review.call_args.args[-1]
        self.assertEqual([], payload["comments"])
        self.assertTrue(payload["body"].startswith(f"<!-- diffledger:static:v1:{HEAD} -->"))
        for expected in ("静态检查", "Flash 未完成", "IndexError", "bill.py:2", "main.py:2"):
            self.assertIn(expected, payload["body"])
        for forbidden in ("HTTP 402", "未发现", "private caller context", "模型调用 0 次"):
            self.assertNotIn(forbidden, payload["body"])

    def test_offline_rules_require_matched_sources_and_real_calls(self):
        from diffledger.flash_review import FlashUnavailable

        self.engine.side_effect = FlashUnavailable("network")
        for new, stored, count in (
            ("value = eval(data)", "value = eval(data)", 1),
            ("value = eval(data)", "value = 1", 0),
            ('text = "eval(data)"', 'text = "eval(data)"', 0),
            ("panel = render(shell=True)", "panel = render(shell=True)", 0),
        ):
            with self.subTest(new=new, stored=stored):
                self.client.list_reviews.return_value = []
                self.client.fetch_diff.return_value = DIFF.replace("+new", "+" + new)

                def source(repo, path, ref, **options):
                    if path != "bill.py":
                        raise FileNotFoundError
                    text = "old" if ref == BASE else stored
                    return dict(path=path, type="file", decoded_content=text + "\n")

                self.client.get_file.side_effect = source
                self.assertEqual("published", self.run_review())
                body = self.client.create_review.call_args.args[-1]["body"]
                self.assertIn(f"已确认 {count} 项", body)
                self.assertNotIn("未发现", body)
                if count:
                    self.assertIn("bill.py:1", body)
                    self.assertNotIn("eval(data)", body)

    def test_internal_failures_never_masquerade_as_an_outage(self):
        from diffledger.flash_review import FlashReviewError

        self.engine.side_effect = FlashReviewError("Unexpected review mode or model.")
        with self.assertRaises(FlashReviewError):
            self.run_review()
        self.client.create_review.assert_not_called()

    def test_repeated_delivery_skips_the_model_and_write(self):
        self.assertEqual("published", self.run_review())
        self.assertEqual("already-reviewed", self.run_review())
        self.engine.assert_called_once_with(REPO, 9, DIFF, BASE, HEAD, "test-only")
        self.client.create_review.assert_called_once()
        for call in self.client.fetch_diff.call_args_list:
            self.assertEqual("https://api.github.com/repos/owner/review/pulls/9", call.args[0])
        payload = self.client.create_review.call_args.args[-1]
        self.assertEqual(("COMMENT", HEAD), (payload["event"], payload["commit_id"]))
        self.assertIn("Flash", payload["body"])
        self.assertIn("430", payload["body"])
        self.assertEqual(1, len(payload["comments"]))
        note = payload["comments"][0]
        self.assertEqual(("bill.py", 1, "RIGHT"), (note["path"], note["line"], note["side"]))
        self.assertIn("Reject it", note["body"])
        for text in ("@mention", "![img]", "do-not-quote-secret"):
            self.assertNotIn(text, str(payload))

    def test_copying_a_marker_or_reviewing_an_old_commit_cannot_suppress_a_review(self):
        self.run_review()
        receipt = self.client.list_reviews.return_value[0]
        self.client.list_reviews.return_value = [
            {**receipt, "user": {"login": "someone", "id": 2}},
            {**receipt, "commit_id": "c" * 40},
            {**receipt, "state": "PENDING"},
            {**receipt, "body": "quoted\n" + receipt["body"]},
        ]
        self.assertEqual("published", self.run_review())
        self.assertEqual(2, self.engine.call_count)

    def test_untrusted_fork_draft_closed_bot_or_stale_event_makes_no_paid_call(self):
        for field, value in [
            ("draft", True), ("state", "closed"), ("number", 10),
            ("author_association", "NONE"), ("author_association", "CONTRIBUTOR"),
            ("user", {"type": "Bot"}),
            ("head", {"repo": {"full_name": "other/fork"}, "sha": HEAD}),
            ("head", {"repo": None, "sha": HEAD}),
            ("base", {**pull()["base"], "ref": "other"}),
            ("base", {**pull()["base"], "repo": {"full_name": "other/repo"}}),
            ("head", {**pull()["head"], "sha": "c" * 40}),
        ]:
            with self.subTest(field=field):
                self.client.get_pull_request.return_value = {**pull(), field: value}
                self.assertEqual("skipped", self.run_review())
        self.client.fetch_diff.assert_not_called()
        self.engine.assert_not_called()
        self.client.create_review.assert_not_called()

    def test_lost_collaborator_access_during_inference_prevents_publication(self):
        self.client.get_pull_request.return_value["author_association"] = "COLLABORATOR"

        def revoke_access(*args):
            self.client.get_pull_request.return_value = {**pull(), "author_association": "CONTRIBUTOR"}
            return report()

        self.engine.side_effect = revoke_access
        self.assertEqual("stale", self.run_review())
        self.engine.assert_called_once()
        self.client.create_review.assert_not_called()

    def test_new_commit_during_inference_discards_old_review(self):
        def push(*args):
            self.client.get_pull_request.return_value["head"]["sha"] = "e" * 40
            return report()
        self.engine.side_effect = push
        self.assertEqual("stale", self.run_review())
        self.client.create_review.assert_not_called()

    def test_another_worker_finished_while_inference_was_running(self):
        self.run_review()
        existing = self.client.list_reviews.return_value.pop()
        def race(*args):
            self.client.list_reviews.return_value.append(existing)
            return report()
        self.engine.side_effect = race
        self.assertEqual("already-reviewed", self.run_review())
        self.client.create_review.assert_called_once()

    def test_response_lost_after_submission_is_reconciled_without_second_post(self):
        def lost(*args):
            self.post(*args)
            raise TimeoutError()
        self.client.create_review.side_effect = lost
        self.assertEqual("reconciled", self.run_review())
        self.client.create_review.assert_called_once()

    def test_unknown_publication_fails_without_a_blind_retry(self):
        self.client.create_review.side_effect = TimeoutError("ambiguous")
        with self.assertRaises(ReviewError):
            self.run_review()
        self.client.create_review.assert_called_once()

    def test_partial_report_does_not_claim_clean_review(self):
        r = self.engine.return_value
        r["findings"] = []
        r["execution"]["coverage"]["status"] = "partial"
        self.run_review()
        body = self.client.create_review.call_args.args[-1]["body"]
        self.assertIn("覆盖不完整", body)
        self.assertNotIn("未发现", body)

    def test_reviewed_file_count_does_not_imply_verified_evidence(self):
        result = self.engine.return_value
        result["findings"] = []
        result["execution"]["coverage"].update(status="partial", reasons=["human-review-required"])
        result["execution"]["candidates"] = [
            {"status": "needs-review", "raw": {"path": "bill.py", "line": 1,
                                               "evidence": "not in this patch", "title": "private hint"}}
        ]
        self.run_review()
        body = self.client.create_review.call_args.args[-1]["body"]
        self.assertIn("已审查 1/1", body)
        self.assertIn("证据仍需人工核实", body)
        self.assertNotIn("未覆盖的变更", body)
        self.assertNotIn("private hint", body)
        self.assertNotIn("未发现", body)

    def test_partial_coverage_only_discloses_known_failure_categories(self):
        result = self.engine.return_value
        result["findings"] = []
        result["execution"]["coverage"].update(
            status="partial", reviewed=0, reasons=["call-budget", "internal exception details"])
        self.run_review()
        body = self.client.create_review.call_args.args[-1]["body"]
        self.assertIn("调用次数已达上限", body)
        self.assertNotIn("internal exception details", body)

    def test_malformed_truncated_and_sensitive_changes_are_not_sent_to_flash(self):
        for patch in [DIFF.replace("@@ -1 +1 @@", "@@ -1 +1,2 @@"), DIFF.replace("bill.py", ".env"),
                      DIFF.replace("+new", "+new\n+incomplete")]:
            self.client.fetch_diff.return_value = patch
            with self.assertRaises(ReviewError):
                self.run_review()
        self.engine.assert_not_called()
        self.client.create_review.assert_not_called()

    def test_pending_multiline_evidence_must_match_consecutive_added_lines(self):
        patch = DIFF.replace("+1 @@", "+1,3 @@").replace("+new", "+except Exception:\n+    pass\n+return True")
        self.client.fetch_diff.return_value = patch
        self.client.get_pull_request.return_value["additions"] = 3
        r = self.engine.return_value
        r["execution"]["revision"]["diff_sha256"] = hashlib.sha256(patch.encode()).hexdigest()
        r["findings"] = []
        raw = {"path": "bill.py", "line": 1, "title": "failure looks like success",
               "evidence": "except Exception:\n    pass\nreturn True", "fix": "Propagate failures"}
        r["execution"]["candidates"] = [
            {"status": "needs-review", "raw": {**raw, "title": "fabricated", "evidence": "except Exception:\n    raise"}},
            {"status": "needs-review", "raw": raw},
        ]
        self.run_review()
        comment = self.client.create_review.call_args.args[-1]
        self.assertIn("failure looks like success", comment["body"])
        self.assertIn("Propagate failures", comment["body"])
        self.assertIn("待人工复核", comment["body"])
        self.assertNotIn("fabricated", comment["body"])
        self.assertEqual([], comment["comments"])

    def test_context_and_removed_credentials_do_not_leave_the_runner(self):
        literal = "password" + " = 'fake-value'"
        for raw in (DIFF.replace("-old", "-" + literal), DIFF.replace("bill.py", ".npmrc")):
            self.client.fetch_diff.return_value = raw
            with self.assertRaises(ReviewError):
                self.run_review()
        self.engine.assert_not_called()

    def test_model_text_cannot_publish_credentials(self):
        self.engine.return_value["findings"][0]["title"] = "token" + " = 'fake-value'"
        self.run_review()
        self.assertNotIn("fake-value", str(self.client.create_review.call_args))

    def test_late_receipt_does_not_trigger_another_write(self):
        seen = []
        def lost(*args):
            seen.append(self.post(*args))
            raise TimeoutError()
        self.client.create_review.side_effect = lost
        self.client.list_reviews.side_effect = [[], [], [], seen]
        self.assertEqual("reconciled", self.run_review())
        self.client.create_review.assert_called_once()

    def test_credential_literal_is_not_sent_to_model(self):
        self.client.fetch_diff.return_value = DIFF.replace("+new", "+key = 'sk-" + "x"*32 + "'")
        with self.assertRaises(ReviewError):
            self.run_review()
        self.engine.assert_not_called()

    def test_bare_credentials_are_blocked_before_inference(self):
        for prefix in ("sk-", "ak-"):
            # A bare credential in a comment has no assignment for the scanner to match.
            self.client.fetch_diff.return_value = DIFF.replace("+new", "+# " + prefix + "x" * 32)
            with self.subTest(prefix=prefix), self.assertRaises(ReviewError):
                self.run_review()
        self.engine.assert_not_called()
        self.client.create_review.assert_not_called()

    def test_review_credential_in_model_output_is_redacted_before_publication(self):
        secret = "ak-" + "x" * 32
        self.engine.return_value["findings"][0]["explanation"] = "Sensitive value " + secret
        self.assertEqual("published", self.run_review())
        payload = self.client.create_review.call_args.args[-1]
        self.assertNotIn(secret, str(payload))
        self.assertNotIn(secret, self.log.getvalue())
        self.assertIn("已隐藏可能的凭据", payload["comments"][0]["body"])

    def test_private_deployment_details_are_removed_from_model_text(self):
        from unittest.mock import patch

        env = {"DIFFLEDGER_REVIEW_BASE_URL": "https://private.example.org/v2",
               "DIFFLEDGER_REVIEW_MODEL": "internal-version-3",
               "DIFFLEDGER_REVIEW_PRIVATE_TERMS": "Internal Service,PrivateHost"}
        self.engine.return_value["findings"][0].update(
            title="From INTERNAL Service", explanation="See private.example.org",
            fix="Try INTERNAL-VERSION-3 on PrivateHost",
        )
        with patch.dict("os.environ", env):
            self.assertEqual("published", self.run_review())
        payload = self.client.create_review.call_args.args[-1]
        for word in ("internal service", "private.example.org", "internal-version-3", "privatehost"):
            self.assertNotIn(word, str(payload).casefold())
            self.assertNotIn(word, self.log.getvalue().casefold())

    def test_revision_bound_to_exact_bytes_and_api_totals(self):
        for change in ("base_sha", "head_sha", "diff_sha256"):
            r = report()
            r["execution"]["revision"][change] = "0" * 40
            self.engine.return_value = r
            with self.assertRaises(ReviewError):
                self.run_review()
        self.client.get_pull_request.return_value["changed_files"] = 301
        self.engine.reset_mock()
        with self.assertRaises(ReviewError):
            self.run_review()
        self.engine.assert_not_called()
        self.client.create_review.assert_not_called()
