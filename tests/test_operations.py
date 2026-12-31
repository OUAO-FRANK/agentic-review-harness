"""Deployment controls use only loopback and isolated stores."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from evoagent.config import Settings
from evoagent.metrics import Metrics
from evoagent.models import TaskState, TraceEvent
from evoagent.service import ReviewService
from evoagent.store import utc_now


def local_settings(root, **updates):
    return replace(Settings("127.0.0.1", 8080, str(root / "test.db"), 100000, 8,
                            10, "", "", "", "", "", False), **updates)


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_histogram_is_cumulative_and_has_finite_buckets(self):
        metric = Metrics()
        for delay in (0.02, 0.25, 901):
            metric.observe("test", delay)
        text = metric.prometheus()
        self.assertIn('evoagent_test_seconds_bucket{le="0.1"} 1', text)
        self.assertIn('evoagent_test_seconds_bucket{le="1"} 2', text)
        self.assertIn('evoagent_test_seconds_bucket{le="+Inf"} 3', text)
        self.assertIn('evoagent_test_seconds_count 3', text)

    def test_ready_fails_closed_without_echoing_database_error_and_recovers(self):
        service = ReviewService(local_settings(self.root))
        self.addCleanup(service.close)
        self.assertTrue(service.readiness()["ready"])
        with patch.object(service.store.dispatch, "probe", side_effect=OSError("sensitive DSN")):
            status = service.readiness()
            self.assertFalse(status["ready"])
            self.assertNotIn("sensitive", str(status))
        self.assertTrue(service.readiness()["ready"])

    def test_rolling_failure_counts_exclude_old_pending_and_other_tenants(self):
        service = ReviewService(local_settings(self.root))
        self.addCleanup(service.close)
        for name, tenant, when in (("old", "t", "2000-01-01T00:00:00+00:00"),
                                   ("new", "t", utc_now()), ("other", "u", utc_now())):
            service.store.create(name, "a/b", 1, {}, tenant)
            service.store.fail(name, "failed", TraceEvent(1, TaskState.FAILED, "failed", when))
        service.store.create("pending", "a/b", 2, {}, "t", queued=True)
        stats = service.store.dispatch.stats("t", 300)
        self.assertEqual((stats["tasks_total"], stats["tasks_failed"]), (1, 1))
        self.assertEqual(stats["queued"], 1)
        self.assertEqual(stats["running"], 0)

    def test_split_api_needs_shared_queue_and_does_not_start_consumers(self):
        with self.assertRaisesRegex(ValueError, "Redis"):
            ReviewService(local_settings(self.root, process_role="api"))
        with patch("evoagent.service.TaskQueue") as queue:
            api = ReviewService(local_settings(self.root, process_role="api", redis_url="redis://localhost"))
            self.addCleanup(api.close)
            api.start()
            queue.return_value.start.assert_not_called()
            self.assertIsNone(api.dispatcher.thread)
            self.assertFalse(api.publisher._threads)

    def test_only_the_owning_team_can_list_and_replay_an_abandoned_job(self):
        service = ReviewService(local_settings(self.root, review_engine="local"))
        self.addCleanup(service.close)
        service.queue.submit = Mock()
        task_id = service.enqueue_review("a/b", "--- a/y\n+++ b/y\n@@ -1 +1 @@\n-a\n+b\n",
                                         1, tenant_id="alpha")["task_id"]
        job = service.store.dispatch.acquire(task_id, "alpha", 10)
        service.store.dispatch.abandon(job, 10)
        service.store.dispatch.dead(task_id, job["generation"], "alpha")
        letter = {"message_id": task_id, "payload": {"task_id": task_id, "tenant_id": "alpha"}}
        service.queue.dead_letters = Mock(return_value=[letter])
        self.assertEqual(service.dead_letters("beta"), [])
        self.assertFalse(service.replay_delivery("beta", task_id))
        self.assertTrue(service.replay_delivery("alpha", task_id))
        self.assertEqual(service.store.dispatch.get(task_id)["status"], "sent")
        self.assertFalse(service.replay_delivery("alpha", task_id))

    def test_resume_records_intent_when_the_only_slot_is_busy(self):
        service = ReviewService(local_settings(self.root, review_engine="local", tenant_concurrency=1))
        self.addCleanup(service.close)
        service.queue.submit = Mock()
        diff = "--- a/y\n+++ b/y\n@@ -1 +1 @@\n-a\n+b\n"
        task_id = service.enqueue_review("a/b", diff)["task_id"]
        old = service.queue.submit.call_args.args[0]
        service._on_dead_letter(old, "failed")
        busy = service.enqueue_review("a/b", diff)["task_id"]
        self.assertTrue(service.resume_task(task_id)["resumed"])
        self.assertEqual(service.store.get(task_id)["state"], "PENDING")
        self.assertEqual(service.store.dispatch.get(task_id)["status"], "ready")
        self.assertEqual(service.queue.submit.call_count, 2)
        self.assertTrue(service.cancel_task(busy))
        self.assertTrue(service.dispatcher.send())
        service._process_queued(service.queue.submit.call_args.args[0])
        service._on_dead_letter(old, "late failure")
        self.assertEqual(service.store.get(task_id)["state"], "SUCCESS")
        self.assertFalse(service.dead_letters("default"))

    def test_redispatch_after_expired_retry_keeps_the_attempt_limit(self):
        service = ReviewService(local_settings(self.root, review_engine="local", queue_max_attempts=3))
        self.addCleanup(service.close)
        service.queue._executor.submit = Mock()
        service._run_queued = Mock(side_effect=TimeoutError("offline"))
        task_id = service.enqueue_review("a/b", "--- a/y\n+++ b/y\n@@ -1 +1 @@\n-a\n+b\n")["task_id"]
        for attempt in range(1, 4):
            envelope = service.queue._executor.submit.call_args.args[1]
            with patch("evoagent.task_queue.threading.Timer"):
                service.queue._deliver(envelope)
            record = service.store.dispatch.get(task_id)
            self.assertEqual(record["attempts"], attempt)
            with patch("evoagent.dispatch.time.time", return_value=record["due"] + 1):
                self.assertEqual(service.dispatcher.send(), attempt < 3)
        self.assertEqual(service._run_queued.call_count, 3)
        self.assertEqual(service.store.get(task_id)["state"], "FAILED")
        self.assertEqual(service.dead_letters("default")[0]["attempt"], 3)
        self.assertTrue(service.replay_delivery("default", task_id))
        self.assertEqual(service.store.dispatch.get(task_id)["attempts"], 0)

    def test_dead_letters_survive_restart_and_filter_before_limiting(self):
        settings = local_settings(self.root, review_engine="local")
        service = ReviewService(settings)
        try:
            service.queue.submit = Mock()
            task_id = service.enqueue_review("a/b", "--- a/y\n+++ b/y\n@@ -1 +1 @@\n-a\n+b\n",
                                             tenant_id="alpha")["task_id"]
            service._on_dead_letter(service.queue.submit.call_args.args[0], "network")
        finally:
            service.close()
        restarted = ReviewService(settings)
        self.addCleanup(restarted.close)
        restarted.queue.submit = Mock()
        beta = restarted.enqueue_review("a/b", "--- a/y\n+++ b/y\n@@ -1 +1 @@\n-a\n+b\n",
                                        tenant_id="beta")["task_id"]
        restarted._on_dead_letter(restarted.queue.submit.call_args.args[0], "newer error")
        restarted.queue.submit.reset_mock()
        other = [{"message_id": str(i), "payload": {"tenant_id": "beta"}} for i in range(500)]
        restarted.queue.dead_letters = Mock(return_value=other)
        self.assertEqual([x["message_id"] for x in restarted.dead_letters("alpha", 1)], [task_id])
        self.assertEqual([x["message_id"] for x in restarted.dead_letters("beta", 1)], [beta])
        self.assertFalse(restarted.replay_delivery("beta", task_id))
        policies = Mock()
        policies.resolve.return_value.rules = {"retention_days": 1}
        policies.resolve.return_value.version = "v1"
        result = restarted.store.governance.run("alpha", "ops", policies, now=10**10, apply=True)
        self.assertEqual(result["expired"], 1)
        self.assertFalse(restarted.dead_letters("alpha"))
        self.assertFalse(restarted.replay_delivery("alpha", task_id))
        restarted.queue.submit.assert_not_called()

    def test_only_publisher_delivers_comments_in_split_mode(self):
        with patch("evoagent.service.TaskQueue") as queue:
            publisher = ReviewService(local_settings(self.root, process_role="publisher", auto_post_review=True))
            self.addCleanup(publisher.close)
            publisher.publisher.start = Mock()
            publisher.start()
            publisher.publisher.start.assert_called_once()
            queue.return_value.start.assert_not_called()
            self.assertIsNone(publisher.dispatcher.thread)
