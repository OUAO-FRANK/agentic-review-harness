import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from agentic_fake import enable_agentic_service

from evoagent.config import Settings
from evoagent.github_updates import check_preview
from evoagent.review.policy import Policies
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
            max_diff_bytes=100000, max_steps=8, timeout_seconds=10,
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

    def complete(self, head, base=BASE, **totals):
        self.service.github.get_pull_request.return_value = {
            "base": {"sha": base}, "head": {"sha": head}, **totals,
        }
        self.service._process_queued(self.service.queue.submit.call_args.args[0])

    def test_cancel_during_remote_snapshot_stops_before_head_or_review(self):
        from dataclasses import replace

        service = self.service
        service.settings = replace(service.settings, github_context=True)
        service.github.compare_commits.return_value = {"merge_base_commit": {"sha": BASE}}
        task_id = self.trigger(FIRST, "stop-snapshot")["task_id"]

        def cancel_during_read(*args, **kwargs):
            self.assertTrue(service.cancel_task(task_id, "default"))
            raise OSError("interrupted")

        service.github.get_file.side_effect = cancel_during_read
        self.complete(FIRST)
        self.assertEqual(service.github.get_file.call_count, 1)
        self.assertEqual(service.store.get(task_id)["state"], "CANCELLED")
        self.assertIsNone(service.store.publications.get(task_id))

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

    def test_failure_before_dispatch_registration_leaves_the_delivery_retryable(self):
        with patch.object(self.service.store.dispatch, "register", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.trigger(FIRST, "interrupted")
        self.assertIsNone(self.service.store.get_webhook("interrupted"))
        self.assertFalse(self.service.store.list_tasks())
        retry = self.trigger(FIRST, "interrupted")
        self.assertTrue(retry["task_id"])
        self.service.queue.submit.assert_called_once()

    def test_delivery_is_already_bound_before_broker_io(self):
        self.service.queue.submit.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.trigger(FIRST, "committed")
        task, = self.service.store.list_tasks()
        self.assertEqual(task["id"], self.service.store.get_webhook("committed")["task_id"])
        self.assertEqual(task["id"], self.trigger(FIRST, "committed")["task_id"])
        self.assertEqual(1, len(self.service.store.list_tasks()))

    def test_unattached_legacy_delivery_can_recover_with_the_original_digest_only(self):
        self.service.store.claim_webhook("legacy", "default", "pull_request", "legacy")
        result = self.trigger(FIRST, "legacy")
        self.assertTrue(result["task_id"])
        self.assertEqual(result["task_id"], self.service.store.get_webhook("legacy")["task_id"])
        self.service.queue.submit.assert_called_once()
        self.service.store.claim_webhook("conflict", "default", "pull_request", "old")
        with self.assertRaisesRegex(ValueError, "different payload"):
            self.trigger(NEXT, "conflict")
        self.assertEqual(1, len(self.service.store.list_tasks()))

    def test_concurrent_identical_webhook_without_shas_also_gets_one_task(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda n: self.trigger(None, "no-refs"), range(4)))
        task_id = responses[0]["task_id"]
        self.assertTrue(task_id)
        self.assertEqual({task_id}, {event["task_id"] for event in responses})
        self.assertEqual(1, len(self.service.store.list_tasks()))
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
        execution = task["report"]["execution"]
        self.assertEqual("empty", execution["coverage"]["status"])
        self.assertEqual(NEXT, execution["revision"]["head_sha"])
        self.assertEqual(0, execution["llm_calls"])
        self.assertEqual("incremental", task["report"]["collaboration"]["review_scope"]["mode"])

    def test_previous_partial_or_excluded_review_cannot_skip_unreviewed_files(self):
        remote = self.service.github
        remote.fetch_diff.return_value = "diff --git a/a.py b/a.py\nold mode 100644\nnew mode 100755\n"
        task_id = self.trigger(FIRST, "partial")["task_id"]
        self.complete(FIRST)
        previous = self.service.store.get(task_id)
        self.assertEqual("SUCCESS", previous["state"])
        self.assertEqual("partial", previous["report"]["execution"]["coverage"]["status"])
        remote.fetch_diff.return_value = "diff --git a/a.png b/a.png\nBinary files a/a.png and b/a.png differ\n"
        task_id = self.trigger(NEXT, "excluded")["task_id"]
        self.complete(NEXT)
        self.assertEqual("excluded", self.service.store.get(task_id)["report"]["execution"]["coverage"]["status"])
        remote.fetch_diff.return_value = FULL
        self.trigger(REWRITTEN, "after-partial")
        self.complete(REWRITTEN)
        remote.compare_commits.assert_not_called()

    def test_full_pr_truncation_is_visible_and_cannot_seed_a_delta(self):
        remote = self.service.github
        task_id = self.trigger(FIRST, "truncated")["task_id"]
        self.complete(FIRST, changed_files=301, additions=301, deletions=301)
        task = self.service.store.get(task_id)
        scope = task["report"]["execution"]["coverage"]
        self.assertEqual("partial", scope["status"])
        self.assertEqual((301, 1, 300), (scope["total"], scope["reviewed"], scope["unreviewed"]))
        self.assertIn("incomplete-diff", scope["reasons"])
        self.assertEqual("neutral", check_preview(task)["conclusion"])
        self.trigger(NEXT, "after-truncation")
        self.complete(NEXT)
        remote.compare_commits.assert_not_called()

    def test_full_pr_wrong_line_totals_do_not_claim_file_coverage(self):
        task_id = self.trigger(FIRST, "different-totals")["task_id"]
        self.complete(FIRST, changed_files=1, additions=8, deletions=1)
        scope = self.service.store.get(task_id)["report"]["execution"]["coverage"]
        self.assertEqual("partial", scope["status"])
        self.assertEqual((1, 0, 1), (scope["total"], scope["reviewed"], scope["unreviewed"]))
        self.assertIn("incomplete-diff", scope["reasons"])

    def test_complete_large_pr_is_checked_against_totals_without_a_300_file_cap(self):
        self.service.github.fetch_diff.return_value = "".join(
            FULL.replace("a.py", f"{i}.py") for i in range(301)
        )
        task_id = self.trigger(FIRST, "all-files")["task_id"]
        self.complete(FIRST, changed_files=301, additions=301, deletions=301)
        scope = self.service.store.get(task_id)["report"]["execution"]["coverage"]
        self.assertEqual(301, scope["total"])
        self.assertNotIn("incomplete-diff", scope["reasons"])

    def test_exhausted_task_stops_new_work_and_keeps_completed_group(self):
        self.service.policies = Policies({"defaults": {"max_calls": 3}})
        self.service.reviewer.pipeline.workers.max_concurrent_groups = 1
        self.service.github.fetch_diff.return_value = "".join(
            FULL.replace("a.py", f"lib{i}/file.py") for i in range(8)
        )
        task_id = self.trigger(FIRST, "small-quota")["task_id"]
        store = self.service.store
        with patch.object(store.usage, "reserve", wraps=store.usage.reserve) as attempts, \
                patch.object(store, "save_checkpoints", wraps=store.save_checkpoints) as writes:
            self.complete(FIRST, changed_files=8, additions=8, deletions=8)
        # Lead and one pair of workers fit. The first refusal ends scheduling.
        self.assertEqual(4, attempts.call_count)
        batches = [[node for node, _, _ in call.args[1]] for call in writes.call_args_list]
        snapshots = [names for names in batches if any(n.startswith("review-group-") for n in names)]
        self.assertEqual(2, len(snapshots))
        self.assertTrue(all("agentic-lead-session" in names for names in snapshots))
        checkpoints = store.load_checkpoints(task_id)
        groups = [row for name, row in checkpoints.items() if name.startswith("review-group-")]
        self.assertCountEqual(["completed", "failed"], [row["status"] for row in groups])
        session = checkpoints["agentic-lead-session"]["state"]["session"]
        self.assertEqual(3, len(session["worker_results"]))
        for group in groups:
            for key, worker in group["state"]["worker_results"].items():
                self.assertEqual(session["worker_results"][key], worker)
        coverage = store.get(task_id)["report"]["execution"]["coverage"]
        self.assertIn("call-budget", coverage["reasons"])
        self.assertEqual((8, 0), (coverage["total"], coverage["reviewed"]))

    def test_budget_refusal_drains_the_worker_holding_the_last_ticket(self):
        from threading import Event
        from evoagent.runtime import RuntimeBudgetExceeded

        self.service.policies = Policies({"defaults": {"max_calls": 2}})
        self.service.reviewer.pipeline.workers.max_concurrent_groups = 2
        self.service.github.fetch_diff.return_value = "".join(
            FULL.replace("a.py", f"lib{i}/file.py") for i in range(6)
        )
        task_id = self.trigger(FIRST, "concurrent-quota")["task_id"]
        store = self.service.store
        reserve = store.usage.reserve
        refused = Event()

        def hold_last_ticket(task, tenant, role, *args):
            try:
                ticket = reserve(task, tenant, role, *args)
            except RuntimeBudgetExceeded:
                refused.set()
                raise
            if role != "lead" and not refused.wait(5):
                raise TimeoutError("peer never requested its ticket")
            return ticket

        with patch.object(store.usage, "reserve", side_effect=hold_last_ticket) as attempts:
            self.complete(FIRST, changed_files=6, additions=6, deletions=6)
        self.assertTrue(refused.is_set())
        self.assertLessEqual(attempts.call_count, 4)
        checkpoints = store.load_checkpoints(task_id)
        groups = [row for name, row in checkpoints.items() if name.startswith("review-group-")]
        self.assertEqual(["failed", "failed"], [row["status"] for row in groups])
        session = checkpoints["agentic-lead-session"]["state"]["session"]
        completed = [row for row in session["worker_results"].values() if row["status"] == "completed"]
        self.assertEqual(len(completed), 1)
        self.assertTrue(any(completed[0]["run_id"] in row["state"]["worker_results"] for row in groups))

    def test_per_request_token_refusal_still_allows_smaller_peers(self):
        from evoagent.runtime import RuntimeBudgetExceeded

        self.service.reviewer.pipeline.workers.max_concurrent_groups = 1
        self.service.github.fetch_diff.return_value = FULL + FULL.replace("a.py", "lib/b.py")
        task_id = self.trigger(FIRST, "oversize-assignment")["task_id"]
        store = self.service.store
        reserve = store.usage.reserve
        skipped = False

        def reject_once(task, tenant, role, *args):
            nonlocal skipped
            if role != "lead" and not skipped:
                skipped = True
                raise RuntimeBudgetExceeded("token-budget")
            return reserve(task, tenant, role, *args)

        with patch.object(store.usage, "reserve", side_effect=reject_once):
            self.complete(FIRST, changed_files=2, additions=2, deletions=2)
        checkpoints = store.load_checkpoints(task_id)
        groups = [row["status"] for name, row in checkpoints.items() if name.startswith("review-group-")]
        self.assertCountEqual(["failed", "completed"], groups)
        self.assertIn("token-budget", store.get(task_id)["report"]["execution"]["coverage"]["reasons"])

    def test_new_policy_starts_with_a_full_review(self):
        self.trigger(FIRST, "old")
        self.complete(FIRST)
        self.service.policies = Policies({"defaults": {"max_queries": 8}})
        self.trigger(NEXT, "new")
        self.complete(NEXT)
        self.service.github.compare_commits.assert_not_called()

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
