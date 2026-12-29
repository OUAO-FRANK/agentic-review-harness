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

    def test_only_publisher_delivers_comments_in_split_mode(self):
        with patch("evoagent.service.TaskQueue") as queue:
            publisher = ReviewService(local_settings(self.root, process_role="publisher", auto_post_review=True))
            self.addCleanup(publisher.close)
            publisher.publisher.start = Mock()
            publisher.start()
            publisher.publisher.start.assert_called_once()
            queue.return_value.start.assert_not_called()
            self.assertIsNone(publisher.dispatcher.thread)
