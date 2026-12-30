import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import Mock, call, patch

from evoagent.config import Settings
from evoagent.service import ReviewService
from agentic_fake import enable_agentic_service


FINDING_DIFF = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n"


class ServiceTests(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.addCleanup(os.unlink, self.path)
        self.settings = Settings(
            host="127.0.0.1", port=8080, db_path=self.path, max_diff_bytes=10000,
            max_steps=8, timeout_seconds=10, llm_base_url="", llm_api_key="", llm_model="",
            github_webhook_secret="", github_token="", auto_post_review=False,
        )

    def test_shutdown_drains_workers_before_closing_pool(self):
        service = ReviewService.__new__(ReviewService)
        operations = Mock()
        service.queue = operations.queue
        service.publisher = operations.publisher
        service.store = operations.store
        service.close()
        self.assertEqual(operations.mock_calls, [
            call.queue.close(wait=True), call.publisher.close(wait=True), call.store.close(),
        ])

    def test_queued_pr_review_reconciles_comments_after_ambiguous_write(self):
        service = enable_agentic_service(
            ReviewService(replace(self.settings, auto_post_review=True))
        )
        self.addCleanup(service.queue.close)
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n"
        url = "https://api.github.com/repos/org/repo/pulls/1"
        task_id, _ = service._create_deferred_task(
            "org/repo", 1, "github-webhook", "default", {"diff_url": url}
        )
        client = Mock()
        client.get_pull_request.return_value = {
            "state": "open", "base": {"sha": "a" * 40}, "head": {"sha": "b" * 40},
        }
        client.fetch_diff.return_value = diff
        posted = []
        client.list_review_comments.return_value = []
        client.list_reviews.side_effect = lambda *_: posted.copy()

        def accept_then_timeout(_repository, _number, review):
            posted.append(review)
            raise TimeoutError("response lost after review was accepted")

        client.create_review.side_effect = accept_then_timeout
        service.github = client
        payload = {
            "task_id": task_id, "repository": "org/repo", "pull_request": 1,
            "diff_url": url, "github_issue_url": "https://api.github.com/repos/org/repo/issues/1",
        }
        service._process_queued(payload)
        saved = service.store.get(task_id)
        self.assertEqual("SUCCESS", saved["state"])
        self.assertTrue(saved["report"]["findings"])
        self.assertEqual("PENDING", service.store.publications.get(task_id)["status"])
        client.create_review.assert_not_called()

        service.publisher.clock = lambda: 100
        self.assertTrue(service.publisher.run_one())
        self.assertEqual("SENDING", service.store.publications.get(task_id)["status"])
        restarted = ReviewService(replace(self.settings, auto_post_review=True))
        self.addCleanup(restarted.queue.close)
        restarted.github = client
        restarted.publisher.clock = lambda: 160
        self.assertTrue(restarted.publisher.run_one())
        self.assertEqual("PUBLISHED", restarted.store.publications.get(task_id)["status"])
        client.create_review.assert_called_once()
        self.assertTrue(posted)
        self.assertEqual({("a.py", 1, "RIGHT")}, {
            (comment["path"], comment["line"], comment["side"])
            for comment in posted[0]["comments"]
        })

    def test_end_to_end_review(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n"
        service = enable_agentic_service(ReviewService(self.settings))
        result = service.create_review("org/repo", diff, 1)
        task = service.store.get(result["task_id"])
        service.queue.close()
        self.assertEqual("SUCCESS", result["state"])
        self.assertEqual("SEC-EVAL", result["report"]["findings"][0]["rule_id"])
        self.assertEqual("agentic", result["report"]["run_mode"]["effective"])
        self.assertEqual(
            "ACTIVE",
            result["report"]["collaboration"]["finding_lifecycle"][0]["status"],
        )
        self.assertEqual(
            result["report"]["collaboration"]["finding_lifecycle"],
            task["report"]["collaboration"]["finding_lifecycle"],
        )
        self.assertEqual(
            ["lead", "security", "correctness-reliability", "critic"],
            result["report"]["collaboration"]["roles"],
        )
        self.assertEqual(5, result["report"]["execution"]["llm_calls"])
        self.assertEqual("normal", result["report"]["collaboration"]["risk_level"])
        role_calls = {}
        for entry in result["report"]["execution"]["model_call_log"]:
            role_calls[entry["role"]] = role_calls.get(entry["role"], 0) + 1
        self.assertEqual({
            "lead": 2, "security": 1,
            "correctness-reliability": 1, "critic": 1,
        }, role_calls)
        self.assertEqual(0, result["report"]["collaboration"]["revision_rounds"])
        self.assertGreater(result["report"]["execution"]["tool_calls"], 0)
        self.assertEqual([], task["collaboration"])
        self.assertNotIn("base_sha", task["input"])
        self.assertNotIn("head_sha", task["input"])

    def test_sync_review_stores_the_normalized_revision_pair_with_the_diff(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+value = 1\n"
        service = enable_agentic_service(ReviewService(self.settings))
        try:
            result = service.create_review("org/repo", diff, base_sha="A" * 40, head_sha="B" * 40)
            task_id = result["task_id"]
            task_input = service.store.get(task_id)["input"]
            self.assertEqual(("a" * 40, "b" * 40), (task_input["base_sha"], task_input["head_sha"]))
            self.assertEqual(diff, service.store.get_task_payload(task_id))
        finally:
            service.queue.close()

    def test_invalid_revision_pairs_are_rejected_before_saving_any_task(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+value = 1\n"
        service = enable_agentic_service(ReviewService(self.settings))
        try:
            for submit in (service.create_review, service.enqueue_review):
                for revisions in (
                    {"base_sha": "a" * 40},
                    {"head_sha": "b" * 40},
                    {"base_sha": "g" * 40, "head_sha": "b" * 40},
                    {"base_sha": "a" * 40, "head_sha": ""},
                ):
                    with self.subTest(submit=submit.__name__, revisions=revisions):
                        with self.assertRaisesRegex(ValueError, "40-character hex"):
                            submit("org/repo", diff, **revisions)
            self.assertEqual([], service.store.list_tasks())
        finally:
            service.queue.close()

    def test_rejects_large_diff(self):
        service = enable_agentic_service(ReviewService(self.settings))
        with self.assertRaises(ValueError):
            service.create_review("org/repo", "x" * 10001)

    def test_task_creation_rolls_back_if_the_diff_cannot_be_written(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.queue.close)
        with service.store._connection() as conn:
            conn.execute("""
                CREATE TRIGGER reject_diff BEFORE INSERT ON task_payloads
                BEGIN SELECT RAISE(ABORT, 'simulated diff failure'); END
            """)

        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated diff failure"):
            service.enqueue_review("org/repo", FINDING_DIFF, 1)

        self.assertEqual([], service.store.list_tasks())

    def test_resumed_api_review_keeps_revision_and_publication_settings(self):
        settings = replace(self.settings, auto_post_review=True)
        service = enable_agentic_service(ReviewService(settings))
        self.addCleanup(service.queue.close)
        service.queue.submit = Mock()
        pending = service.enqueue_review(
            "org/repo", FINDING_DIFF, 1, base_sha="a" * 40, head_sha="B" * 40,
            github_issue_url="https://api.github.com/repos/org/repo/issues/1", installation_id=17,
        )
        task_id = pending["task_id"]
        service.queue.submit.assert_called_once_with(
            {"task_id": task_id, "tenant_id": "default", "execution_generation": 1}, message_id=task_id,
        )
        restarted = enable_agentic_service(ReviewService(settings))
        self.addCleanup(restarted.queue.close)
        restarted.queue.submit = Mock()

        restarted.resume_task(task_id, "default")
        restarted._process_queued(restarted.queue.submit.call_args.args[0])

        saved = restarted.store.get(task_id, "default")
        self.assertEqual("SUCCESS", saved["state"])
        [finding] = saved["report"]["collaboration"]["finding_lifecycle"]
        self.assertEqual("b" * 40, finding["head_sha"])
        with restarted.store._connection() as conn:
            row = conn.execute(
                "SELECT installation_id,status FROM publication_outbox WHERE task_id=?", (task_id,),
            ).fetchone()
        self.assertEqual((17, "PENDING"), tuple(row))

    def test_limited_server_admits_older_work_before_a_new_arrival(self):
        from threading import Event

        service = ReviewService(replace(self.settings, tenant_concurrency=1, review_engine="local"))
        self.addCleanup(service.close)
        # Simulate a committed request whose original notification was lost.
        with patch.object(service, "_enqueue_task"), patch("evoagent.dispatch.time.time", return_value=100):
            older = service.enqueue_review("org/repo", FINDING_DIFF)["task_id"]

        release, submitted = Event(), Event()
        run = service.dispatcher._run

        def delayed_start():
            if release.wait(5):
                run()

        service.queue.submit = Mock(side_effect=lambda *_args, **_kwargs: submitted.set())
        with patch.object(service.dispatcher, "_run", side_effect=delayed_start):
            service.start()
            try:
                newer = service.enqueue_review("org/repo", FINDING_DIFF)["task_id"]
            finally:
                release.set()
            self.assertTrue(submitted.wait(5))
        self.assertEqual(older, service.queue.submit.call_args.kwargs["message_id"])
        self.assertEqual("ready", service.store.dispatch.get(newer)["status"])

    def test_cancelling_a_reserved_job_wakes_dispatch_only_after_success(self):
        service = ReviewService(replace(self.settings, tenant_concurrency=1, review_engine="local"))
        self.addCleanup(service.close)
        service.queue.submit = Mock()
        task = service.enqueue_review("org/repo", FINDING_DIFF)["task_id"]
        service.start()
        with patch.object(service.dispatcher.wake, "set", wraps=service.dispatcher.wake.set) as notify:
            self.assertFalse(service.cancel_task(task, "elsewhere"))
            notify.assert_not_called()
            self.assertTrue(service.cancel_task(task, "default"))
            notify.assert_called_once_with()

    def test_process_loss_between_commit_and_queue_is_reconciled_without_manual_resume(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.close)
        with patch.object(service, "_enqueue_task", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                service.enqueue_review("org/repo", FINDING_DIFF)
        [pending] = service.store.list_tasks()
        restarted = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(restarted.close)
        restarted.queue.submit = Mock()
        self.assertTrue(restarted.dispatcher.send())
        payload = restarted.queue.submit.call_args.args[0]
        restarted._process_queued(payload)
        self.assertFalse(restarted.dispatcher.send())
        self.assertEqual(restarted.store.get(pending["id"])["state"], "SUCCESS")

    def test_cancel_releases_the_slot_without_a_worker_and_rejects_notifications(self):
        service = enable_agentic_service(ReviewService(replace(self.settings, tenant_concurrency=1)))
        self.addCleanup(service.close)
        service.queue.submit = Mock()
        first = service.enqueue_review("org/repo", FINDING_DIFF)["task_id"]
        old = service.queue.submit.call_args.args[0]
        waiting = service.enqueue_review("org/repo", FINDING_DIFF)["task_id"]
        self.assertEqual("ready", service.store.dispatch.get(waiting)["status"])
        self.assertFalse(service.cancel_task(first, "other"))
        self.assertTrue(service.cancel_task(first, "default"))
        self.assertEqual("CANCELLED", service.store.get(first)["state"])
        self.assertTrue(service.dispatcher.send())
        self.assertEqual(waiting, service.queue.submit.call_args.args[0]["task_id"])
        with patch.object(service, "_run_queued") as run:
            service._process_queued(old)
            run.assert_not_called()
        with self.assertRaisesRegex(ValueError, "cancelled"):
            service.resume_task(first, "default")
        self.assertFalse(service.cancel_task(first, "default"))

    def test_replaced_notification_does_not_run_a_new_lease(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.close)
        service.queue.submit = Mock()
        first = service.enqueue_review("org/repo", FINDING_DIFF)["task_id"]
        old = service.queue.submit.call_args.args[0]
        service.resume_task(first)
        current = service.queue.submit.call_args.args[0]
        service._process_queued(old)
        self.assertEqual("PENDING", service.store.get(first)["state"])
        service._process_queued(current)
        self.assertEqual("SUCCESS", service.store.get(first)["state"])

    def test_retry_wakeup_runs_once_even_after_broker_redelivery(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.close)
        service.queue.submit = Mock()
        task = service.enqueue_review("org/repo", FINDING_DIFF)["task_id"]
        message = service.queue.submit.call_args.args[0]
        old = dict(message)
        with patch.object(service, "_run_queued", side_effect=TimeoutError("retry")):
            with self.assertRaises(TimeoutError):
                service._process_queued(message)
        service._process_queued(old)
        self.assertEqual(1, service.store.dispatch.get(task)["attempts"])
        service._process_queued(message)
        self.assertEqual("SUCCESS", service.store.get(task)["state"])
        self.assertEqual(2, service.store.dispatch.get(task)["attempts"])

    def test_failed_submission_keeps_a_resumable_task(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.queue.close)
        service.queue.submit = Mock(side_effect=OSError("queue unavailable"))

        with self.assertRaisesRegex(OSError, "queue unavailable"):
            service.enqueue_review("org/repo", FINDING_DIFF, 1)

        [saved] = service.store.list_tasks()
        self.assertEqual("FAILED", saved["state"])
        self.assertEqual(FINDING_DIFF, service.store.get_task_payload(saved["id"]))
        service.queue.submit.side_effect = None
        service.resume_task(saved["id"])
        service._process_queued(service.queue.submit.call_args.args[0])
        self.assertEqual("SUCCESS", service.store.get(saved["id"])["state"])

    def test_submit_timeout_does_not_overwrite_a_completed_task(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.queue.close)

        def accept_then_timeout(payload, *, message_id):
            service._process_queued(payload)
            raise TimeoutError("queue response was lost")

        service.queue.submit = Mock(side_effect=accept_then_timeout)
        with self.assertRaisesRegex(TimeoutError, "queue response was lost"):
            service.enqueue_review("org/repo", FINDING_DIFF)

        [saved] = service.store.list_tasks()
        task = service.store.get(saved["id"])
        self.assertEqual("SUCCESS", task["state"])
        self.assertNotIn("FAILED", [event["state"] for event in task["trace"]])

    def test_rollout_observation_failure_cannot_change_successful_review_response(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.queue.close)
        service.releases.observe = Mock(side_effect=OSError("rollout database unavailable"))

        with self.assertLogs("evoagent.service", level="ERROR"):
            result = service.create_review("org/repo", FINDING_DIFF, 1)

        self.assertEqual("SUCCESS", result["state"])
        self.assertEqual("SUCCESS", service.store.get(result["task_id"])["state"])
        service.releases.observe.assert_called_once()

    def test_completed_queued_review_does_not_record_another_rollout_result(self):
        service = enable_agentic_service(ReviewService(self.settings))
        self.addCleanup(service.queue.close)
        service.queue.submit = Mock()
        service.releases.observe = Mock()
        service.enqueue_review("org/repo", FINDING_DIFF)
        payload = service.queue.submit.call_args.args[0]

        service._process_queued(payload)
        service._process_queued(payload)

        service.releases.observe.assert_called_once_with("default", "llm-review", False, "stable")

    def test_completed_review_feedback_is_persisted_and_listed_per_task(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n"
        service = enable_agentic_service(ReviewService(self.settings))
        result = service.create_review("org/repo", diff, 1)
        task_id = result["task_id"]

        feedback = service.record_feedback(
            task_id, "false_positive", result["report"]["findings"][0], "不是实际风险",
        )

        self.assertEqual({"recorded": True, "category": "false_positive"}, feedback)
        cases = service.store.list_task_failure_cases(task_id, "default")
        self.assertEqual(1, len(cases))
        self.assertEqual("false_positive", cases[0]["category"])
        self.assertEqual("SEC-EVAL", cases[0]["payload"]["finding"]["rule_id"])
        service.queue.close()


if __name__ == "__main__":
    unittest.main()
