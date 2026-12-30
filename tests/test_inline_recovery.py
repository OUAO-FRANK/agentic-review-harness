"""Crash recovery for synchronous callers of a running API process."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from evoagent.service import ReviewService
from test_operations import local_settings


CHANGE = "--- a/rates.py\n+++ b/rates.py\n@@ -1 +1 @@\n-value = 4\n+value = 6\n"


class InlineReviewTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = local_settings(root, review_engine="local", queue_lease_seconds=60)
        self.service = ReviewService(self.config)
        self.addCleanup(self.service.close)
        self.service.start()

    def test_releasing_a_quota_slot_wakes_the_dispatcher_before_idle_poll(self):
        import threading
        from contextlib import nullcontext
        from unittest.mock import Mock
        from evoagent.dispatch import Dispatcher

        waiting = threading.Event()
        reconsidered = threading.Event()
        store = Mock()
        store.executing.return_value = nullcontext()

        def reserve(*args, **kwargs):
            if waiting.is_set():
                reconsidered.set()
            waiting.set()
            return None

        store.reserve.side_effect = reserve
        dispatcher = Dispatcher(store, Mock(), 60, tenant_limit=1)
        self.addCleanup(dispatcher.close)
        dispatcher.start()
        self.assertTrue(waiting.wait(3))
        with dispatcher.running({"task_id": "finished", "generation": 2}):
            pass
        self.assertTrue(reconsidered.wait(0.5), "free capacity waited for the next one-second poll")

    def test_crash_before_first_checkpoint_leaves_a_recoverable_input(self):
        service = self.service
        with patch.object(service, "_execute_review", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                service.create_review("org/example", CHANGE, 51, actor="operator")
        task, = service.store.list_tasks()
        key = task["id"]
        lease = service.store.dispatch.get(key)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["status"], "running")
        service.close()

        newer = ReviewService(self.config)
        self.addCleanup(newer.close)
        dispatch = newer.store.dispatch
        self.assertIsNone(dispatch.reserve(60, task_id=key, now=lease["due"]-1))
        reclaimed = dispatch.reserve(60, task_id=key, now=lease["due"]+1)
        self.assertEqual(newer.store.get_task_payload(key), CHANGE)
        message = {"task_id": key, "tenant_id": "default", "execution_generation": reclaimed["generation"]}
        newer._process_queued(message)
        newer._process_queued(message)
        stored = newer.store.get(key)
        self.assertEqual(stored["state"], "SUCCESS")
        self.assertEqual(stored["report"]["execution"]["llm_calls"], 0)
        self.assertEqual(sum(t["state"] == "SUCCESS" for t in stored["trace"]), 1)
        self.assertEqual(dispatch.get(key)["attempts"], 2)
        self.assertEqual(dispatch.get(key)["status"], "done")

    def test_sync_reply_preserves_report_and_completes_the_lease(self):
        result = self.service.create_review("org/example", CHANGE, 52, actor="operator")
        self.assertEqual(result["state"], "SUCCESS")
        self.assertEqual(result["report"]["execution"]["coverage"]["status"], "complete")
        dispatch = self.service.store.dispatch
        lease = dispatch.get(result["task_id"])
        self.assertEqual(lease["status"], "done")
        self.assertEqual(lease["attempts"], 1)
        self.assertIsNone(dispatch.reserve(2, now=lease["due"]+100))

    def test_explicit_failure_is_terminal_until_the_operator_resumes_it(self):
        with patch("evoagent.service.Workspace.prepare", side_effect=ValueError("fixture setup failed")):
            with self.assertRaisesRegex(ValueError, "fixture setup failed"):
                self.service.create_review("org/example", CHANGE, 53)
        task, = self.service.store.list_tasks()
        self.assertEqual(task["state"], "FAILED")
        dispatch = self.service.store.dispatch
        lease = dispatch.get(task["id"])
        self.assertIsNone(dispatch.reserve(5, task_id=task["id"], now=lease["due"]+1))
        with patch.object(self.service.queue, "submit") as submit:
            self.service.resume_task(task["id"], "default")
        submit.assert_called_once()
        self.service._process_queued(submit.call_args.args[0])
        self.assertEqual(self.service.store.get(task["id"])["state"], "SUCCESS")

    def test_non_server_callers_keep_the_existing_direct_contract(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        local = ReviewService(local_settings(root, review_engine="local"))
        self.addCleanup(local.close)
        result = local.create_review("org/example", CHANGE)
        self.assertIsNone(local.store.dispatch.get(result["task_id"]))
