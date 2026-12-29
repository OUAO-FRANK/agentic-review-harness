"""Opt-in contract across separate API, worker and publisher connections.

Only use dedicated test services. Nothing is sent to an external model or repository.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from evoagent.service import ReviewService
from evoagent.task_queue import TaskQueue
from test_operations import local_settings

DSN = os.environ.get("DIFFLEDGER_TEST_POSTGRES_DSN")
REDIS = os.environ.get("DIFFLEDGER_TEST_REDIS_URL")
DIFF = "--- a/item.py\n+++ b/item.py\n@@ -1 +1 @@\n-size = 2\n+size = 3\n"


@unittest.skipUnless(DSN and REDIS, "set test PostgreSQL DSN and Redis URL")
class SplitPlatformTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from redis import Redis

        namespace = "review_test_" + uuid4().hex
        schema = sql.Identifier(namespace)
        admin = self.enterContext(psycopg.connect(DSN, autocommit=True))
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        self.enterContext(patch.multiple(TaskQueue, STREAM=namespace, DLQ=namespace + ":dead"))
        broker = self.enterContext(Redis.from_url(REDIS))
        self.addCleanup(broker.delete, TaskQueue.STREAM, TaskQueue.DLQ)
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = local_settings(home, review_engine="local", database_url=make_conninfo(
            DSN, options=f"-csearch_path={namespace}"), redis_url=REDIS,
            queue_lease_seconds=3, tenant_concurrency=3, auto_post_review=True)

    def service(self, role):
        service = ReviewService(replace(self.settings, process_role=role))
        self.addCleanup(service.close)
        self.assertEqual(type(service.store).__name__, "PostgresTaskStore")
        self.assertTrue(service.readiness()["ready"])
        return service

    def wait_until(self, predicate):
        deadline = time.monotonic() + 30
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("timed out waiting for review delivery")
            time.sleep(.08)

    def test_recover_then_process_duplicate_notifications_and_publish_once(self):
        self.enterContext(patch("evoagent.publication_outbox._RECONCILE_DELAY", .2))
        api = self.service("api")
        # Simulate process exit after the transaction and before any call to Redis.
        with patch.object(api, "_enqueue_task", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                api.enqueue_review("org/app", DIFF, 1, github_issue_url="loopback")
        [abandoned] = api.store.list_tasks()
        self.assertEqual(api.store.dispatch.get(abandoned["id"])["status"], "ready")
        api.close()
        restarted = self.service("api")
        worker = self.service("worker")
        publisher = self.service("publisher")
        receipts = {}

        def record(repo, number, payload):
            receipts.setdefault(number, []).append(payload)
            if number == 1:
                raise TimeoutError("remote accepted write before disconnect")

        client = Mock()
        client.get_pull_request.return_value = {"base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
        client.fetch_diff.return_value = DIFF
        client.create_review.side_effect = record
        client.list_reviews.side_effect = lambda _, n: receipts.get(n, [])
        publisher.publisher.client_for_installation = lambda _: client
        for service in (restarted, worker, publisher):
            service.start()

        def enqueue(n):
            return restarted.enqueue_review("org/app", DIFF, n, github_issue_url="loopback")["task_id"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = [abandoned["id"], *pool.map(enqueue, range(2, 9))]
        for task_id in ids:
            restarted.queue.submit({"tenant_id": "default", "task_id": task_id})
        store = restarted.store
        self.wait_until(lambda: all((store.publications.get(k) or {}).get("status") == "PUBLISHED" for k in ids))
        self.assertEqual({n: len(items) for n, items in receipts.items()}, dict.fromkeys(range(1, 9), 1))
        self.assertEqual(store.dispatch.stats("default", 100)["tasks_total"], 8)
        for task_id in ids:
            task = store.get(task_id)
            self.assertEqual(task["report"]["execution"]["llm_calls"], 0)
            self.assertEqual(task["report"]["execution"]["coverage"]["status"], "complete")
            self.assertEqual(store.dispatch.get(task_id)["status"], "done")
        self.assertFalse(worker.queue.dead_letters())

    def test_cancel_and_reissue_before_worker_start_ignore_the_old_stream_entries(self):
        api = self.service("api")
        api.start()
        cancelled = api.enqueue_review("org/app", DIFF, 5)["task_id"]
        active = api.enqueue_review("org/app", DIFF, 6)["task_id"]
        self.assertTrue(api.cancel_task(cancelled, "default"))
        api.resume_task(active, "default")
        self.assertEqual(api.store.dispatch.get(active)["deliveries"], 2)
        api.close()

        worker = self.service("worker")
        worker.start()
        self.wait_until(lambda: worker.store.get(active)["state"] == "SUCCESS")
        self.assertEqual(worker.store.get(cancelled)["state"], "CANCELLED")
        self.assertEqual(worker.store.dispatch.get(cancelled)["attempts"], 0)
        self.assertEqual(worker.store.dispatch.get(active)["attempts"], 1)
        self.assertFalse(worker.queue.dead_letters())
