import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from agentic_fake import enable_agentic_service

from evoagent.config import Settings
from evoagent.review.incremental import comparison_covers_diff
from evoagent.service import ReviewService
from evoagent.task_queue import PermanentTaskError

BASE, FIRST, NEXT, REWRITTEN = (digit * 40 for digit in "abcd")
FULL = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+first = 1\n"
DELTA = "--- a/a.py\n+++ b/a.py\n@@ -2 +2 @@\n-old\n+second = 2\n"


class IncrementalReviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = Settings(
            host="127.0.0.1", port=8080, db_path=str(Path(folder.name, "review.db")),
            max_diff_bytes=10000, max_steps=8, timeout_seconds=10,
            llm_base_url="", llm_api_key="", llm_model="", github_webhook_secret="",
            github_token="", auto_post_review=False,
        )
        self.service = enable_agentic_service(ReviewService(settings))
        self.addCleanup(self.service.queue.close)
        self.service.queue.submit = Mock()
        self.service.github = Mock()
        self.service.github.fetch_diff.return_value = FULL

    def trigger(self, head, delivery, base=BASE, before=None):
        return self.service.handle_github_pull_request({
            "action": "synchronize", "number": 1, "repository": {"full_name": "org/repo"},
            "before": before,
            "pull_request": {
                "base": {"sha": base}, "head": {"sha": head},
                "diff_url": "https://github.com/org/repo/pull/1.diff",
            },
        }, delivery, delivery)

    def complete(self, head, base=BASE):
        self.service.github.get_pull_request.return_value = {
            "base": {"sha": base}, "head": {"sha": head},
        }
        self.service._process_queued(self.service.queue.submit.call_args.args[0])

    def test_concurrent_deliveries_share_one_task_and_reuse_completed_report(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            deliveries = list(pool.map(lambda n: self.trigger(FIRST, str(n)), range(4)))
        task_ids = {entry["task_id"] for entry in deliveries}
        self.assertEqual(1, len(task_ids))
        self.service.queue.submit.assert_called_once()
        self.complete(FIRST)
        replay = self.trigger(FIRST, "again")
        self.assertEqual(task_ids.pop(), replay["task_id"])
        self.assertEqual("SUCCESS", replay["state"])
        self.service.queue.submit.assert_called_once()

    def test_new_head_uses_only_delta_and_force_push_reviews_full_diff(self):
        self.trigger(FIRST, "first")
        self.complete(FIRST)
        remote = self.service.github
        remote.fetch_diff.reset_mock()
        remote.compare_commits.return_value = {
            "status": "ahead", "merge_base_commit": {"sha": FIRST},
            "files": [{"filename": "a.py", "additions": 1, "deletions": 1}],
        }
        remote.fetch_compare_diff.return_value = DELTA
        next_task = self.trigger(NEXT, "next")["task_id"]
        self.complete(NEXT)
        self.assertEqual(DELTA, self.service.store.get_task_payload(next_task))
        self.assertEqual("incremental", self.service.store.get(next_task)["report"]["collaboration"]["review_scope"]["mode"])
        remote.fetch_diff.assert_not_called()

        remote.compare_commits.return_value = {
            "status": "diverged", "merge_base_commit": {"sha": BASE},
        }
        force_task = self.trigger(REWRITTEN, "rewritten")["task_id"]
        self.complete(REWRITTEN)
        self.assertEqual(FULL, self.service.store.get_task_payload(force_task))
        scope = self.service.store.get(force_task)["report"]["collaboration"]["review_scope"]
        self.assertEqual(("full", "non-ancestor"), (scope["mode"], scope["reason"]))

    def test_base_change_with_same_head_gets_full_review(self):
        original = self.trigger(FIRST, "first")
        self.complete(FIRST)
        moved = self.trigger(FIRST, "new-base", base=NEXT)
        self.assertNotEqual(original["task_id"], moved["task_id"])
        self.complete(FIRST, base=NEXT)
        report = self.service.store.get(moved["task_id"])["report"]
        self.assertEqual("full", report["collaboration"]["review_scope"]["mode"])
        self.service.github.compare_commits.assert_not_called()

    def test_comparison_with_missing_hunks_falls_back(self):
        self.trigger(FIRST, "first")
        self.complete(FIRST)
        self.service.github.compare_commits.return_value = {
            "status": "ahead", "merge_base_commit": {"sha": FIRST},
            "files": [{"filename": "a.py", "additions": 2, "deletions": 1}],
        }
        self.service.github.fetch_compare_diff.return_value = DELTA
        result = self.trigger(NEXT, "next")
        self.complete(NEXT)
        report = self.service.store.get(result["task_id"])["report"]
        self.assertEqual("unusable-delta", report["collaboration"]["review_scope"]["reason"])

    def test_matching_totals_for_the_wrong_file_fall_back_to_full_review(self):
        self.trigger(FIRST, "first")
        self.complete(FIRST)
        self.service.github.compare_commits.return_value = {
            "status": "ahead", "merge_base_commit": {"sha": FIRST},
            "files": [{"filename": "different.py", "additions": 1, "deletions": 1}],
        }
        self.service.github.fetch_compare_diff.return_value = DELTA
        result = self.trigger(NEXT, "next")
        self.complete(NEXT)

        task = self.service.store.get(result["task_id"])
        scope = task["report"]["collaboration"]["review_scope"]
        self.assertEqual(("full", "unusable-delta"), (scope["mode"], scope["reason"]))
        self.assertEqual(FULL, self.service.store.get_task_payload(result["task_id"]))

    def test_empty_commit_reuses_scope_without_model_calls(self):
        self.trigger(FIRST, "first")
        self.complete(FIRST)
        self.service.github.compare_commits.return_value = {
            "status": "ahead", "merge_base_commit": {"sha": FIRST}, "files": [],
        }
        self.service.github.fetch_compare_diff.return_value = ""
        result = self.trigger(NEXT, "next")
        self.complete(NEXT)
        task = self.service.store.get(result["task_id"])
        self.assertEqual("SUCCESS", task["state"])
        self.assertEqual([], task["report"]["findings"])
        self.assertEqual({}, task["report"]["execution"])
        self.assertEqual("incremental", task["report"]["collaboration"]["review_scope"]["mode"])

    def test_queued_webhook_cannot_capture_a_later_head(self):
        pending = self.trigger(FIRST, "first")
        with self.assertRaises(PermanentTaskError):
            self.complete(NEXT)
        self.assertIsNone(self.service.store.get_task_payload(pending["task_id"]))
        self.service.github.fetch_diff.assert_not_called()

    def test_rewrite_from_unreviewed_head_falls_back_even_when_anchor_survives(self):
        self.trigger(FIRST, "first")
        self.complete(FIRST)
        self.service.github.compare_commits.side_effect = [
            {"status": "ahead", "merge_base_commit": {"sha": FIRST}},
            {"status": "diverged", "merge_base_commit": {"sha": FIRST}},
        ]
        result = self.trigger(REWRITTEN, "rewrite", before=NEXT)
        self.complete(REWRITTEN)
        self.service.github.fetch_compare_diff.assert_not_called()
        report = self.service.store.get(result["task_id"])["report"]
        self.assertEqual("non-ancestor", report["collaboration"]["review_scope"]["reason"])


class ComparisonCoverageTests(unittest.TestCase):
    def test_rejects_matching_totals_when_counts_are_swapped_between_files(self):
        added = "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+total = 1\n"
        removed = "--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-total = 2\n"
        comparison = {"files": [
            {"filename": "new.py", "additions": 0, "deletions": 1},
            {"filename": "old.py", "additions": 1, "deletions": 0},
        ]}
        self.assertFalse(comparison_covers_diff(added + removed, comparison))
        for file in comparison["files"]:
            file["additions"], file["deletions"] = file["deletions"], file["additions"]
        self.assertTrue(comparison_covers_diff(added + removed, comparison))

    def test_accepts_rename_deletion_and_binary_sections(self):
        renamed = '--- a/old.py\n+++ "b/r\\303\\251sum\\303\\251.py"\n@@ -1 +1 @@\n-old\n+new\n'
        deleted = "--- a/remove.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
        binary = "diff --git a/banner.png b/banner.png\nBinary files a/banner.png and b/banner.png differ\n"
        comparison = {"files": [
            {"filename": "résumé.py", "previous_filename": "old.py", "additions": 1, "deletions": 1},
            {"filename": "remove.py", "additions": 0, "deletions": 1},
            {"filename": "banner.png", "additions": 0, "deletions": 0},
        ]}
        self.assertTrue(comparison_covers_diff(renamed + deleted + binary, comparison))
        self.assertFalse(comparison_covers_diff(renamed + deleted, comparison))
        wrong_source = renamed.replace("--- a/old.py", "--- a/different.py")
        self.assertFalse(comparison_covers_diff(wrong_source + deleted + binary, comparison))

    def test_rejects_a_duplicate_file_section(self):
        comparison = {"files": [{"filename": "a.py", "additions": 2, "deletions": 2}]}
        self.assertFalse(comparison_covers_diff(DELTA + DELTA, comparison))

    def test_rejects_an_unexpected_old_path_in_a_modification(self):
        comparison = {"files": [{"filename": "a.py", "additions": 1, "deletions": 1}]}
        self.assertFalse(comparison_covers_diff(DELTA.replace("--- a/a.py", "--- a/different.py"), comparison))

    def test_rejects_an_ambiguous_metadata_header(self):
        comparison = {"files": [
            {"filename": "y b/z", "previous_filename": "x", "additions": 0, "deletions": 0},
        ]}
        self.assertFalse(comparison_covers_diff("diff --git a/x b/y b/z\n", comparison))
