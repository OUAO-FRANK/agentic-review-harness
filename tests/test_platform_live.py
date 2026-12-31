"""Opt-in contract across separate API, worker and publisher connections.

Only use dedicated test services. Nothing is sent to an external model or repository.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hmac
from http.server import ThreadingHTTPServer
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from evoagent.api import ApiHandler
from evoagent.service import ReviewService
from scripts.benchmark_delivery import CRASH_CODE, LoopbackReviews, Receiver
from evoagent.task_queue import TaskQueue
from github_fixtures import trusted_pull
from test_operations import local_settings

DSN = os.environ.get("DIFFLEDGER_TEST_POSTGRES_DSN")
REDIS = os.environ.get("DIFFLEDGER_TEST_REDIS_URL")
DIFF = "--- a/item.py\n+++ b/item.py\n@@ -1 +1 @@\n-size = 2\n+size = 3\n"


def _serve_role(settings, stream, receiver, ready, stop, crash):
    """Spawned process only. The two crash points leave no opportunity for graceful cleanup."""
    TaskQueue.STREAM, TaskQueue.DLQ = stream, stream + ":dead"
    client = LoopbackReviews(receiver, crash=crash == "reply")
    client.ensure_repository_access = lambda repo: None

    class LocalDelivery(ReviewService):
        def github_client_for_installation(self, installation_id=None):
            return client

        def _capture_review_diff(self, *args):
            diff = super()._capture_review_diff(*args)
            if crash == "captured":
                os._exit(CRASH_CODE)
            return diff

    service = LocalDelivery(settings)
    handler = type("SplitRole", (ApiHandler,), {"service": service, "settings": settings})
    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            server.timeout = .1
            ready.send(server.server_port)
            service.start()
            while not stop.is_set():
                server.handle_request()
    finally:
        service.close()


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
            queue_lease_seconds=3, tenant_concurrency=3, auto_post_review=True, skills_dir=str(home / "skills"))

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

    def test_redis_failure_and_competing_replays_commit_one_recovery(self):
        self.settings = replace(self.settings, queue_max_attempts=2)
        api, peer = self.service("api"), self.service("api")
        worker = self.service("worker")
        worker.start()
        with patch.object(worker, "_run_queued", side_effect=TimeoutError("offline")) as run:
            key = api.enqueue_review("org/app", DIFF, 5)["task_id"]
            self.wait_until(lambda: api.store.dispatch.get(key)["status"] == "dead")
            self.assertEqual(run.call_count, 2)
        self.assertEqual(api.store.get(key)["state"], "FAILED")
        letter, = peer.dead_letters("default")
        self.assertEqual((letter["message_id"], letter["attempt"]), (key, 2))
        self.assertFalse(peer.replay_delivery("other", key))
        start = threading.Barrier(2)

        def replay(client):
            start.wait(timeout=10)
            return client.replay_delivery("default", key)

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(replay, [api, peer])), 1)
        self.wait_until(lambda: api.store.get(key)["state"] == "SUCCESS")
        worker._on_dead_letter(letter["payload"], "stale failure")
        self.assertEqual(peer.store.get(key)["state"], "SUCCESS")
        self.assertEqual(peer.store.dispatch.get(key)["attempts"], 1)
        self.assertEqual(api.dead_letters("default"), [])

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

    def test_signed_webhook_survives_worker_and_publisher_process_loss(self):
        receiver = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
        receiver.receipts = {}
        thread = threading.Thread(target=receiver.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(receiver.shutdown)
        ctx = multiprocessing.get_context("spawn")
        store = self.service("api").store
        signing = uuid4().hex

        def role(name, crash=None):
            options = replace(self.settings, process_role=name, github_webhook_secret=signing)
            read, write = ctx.Pipe(duplex=False)
            stop = ctx.Event()
            child = ctx.Process(target=_serve_role, args=(
                options, TaskQueue.STREAM, receiver.server_port, write, stop, crash,
            ))
            child.start()
            write.close()

            def finish():
                stop.set()
                child.join(10)
                if child.is_alive():
                    child.terminate()
                    child.join(5)
                    self.fail(f"{name} did not stop")
                self.assertEqual(child.exitcode, CRASH_CODE if crash else 0)

            self.addCleanup(finish)
            if crash:
                child.join(30)
                self.assertEqual(child.exitcode, CRASH_CODE)
                read.close()
                return
            with read:
                self.assertTrue(read.poll(20))
                endpoint = f"http://127.0.0.1:{read.recv()}"
            with urlopen(endpoint + "/ready", timeout=10) as response:
                self.assertEqual(json.load(response)["role"], name)
            return endpoint

        api = role("api")
        body = json.dumps({"action": "opened", "number": 42, "repository": {"full_name": "org/app"},
                           "pull_request": {**trusted_pull("org/app", 42, "a"*40, "b"*40),
                                            "issue_url": "loopback"}}).encode()
        headers = {"Content-Type": "application/json", "X-GitHub-Event": "pull_request",
                   "X-Hub-Signature-256": "sha256=" + hmac.digest(signing.encode(), body, "sha256").hex()}

        def notify(_):
            request = Request(api + "/webhooks/github", data=body,
                              headers={**headers, "X-GitHub-Delivery": "delivery-42"})
            with urlopen(request, timeout=10) as response:
                return json.load(response)["task_id"]

        with ThreadPoolExecutor(4) as pool:
            task_id, = set(pool.map(notify, range(4)))
        self.assertTrue(task_id)
        role("worker", "captured")
        self.assertTrue(store.get_task_payload(task_id))
        self.assertEqual(store.dispatch.get(task_id)["status"], "running")
        worker = role("worker")
        self.wait_until(lambda: store.get(task_id)["state"] == "SUCCESS")
        self.assertEqual(store.dispatch.get(task_id)["attempts"], 2)
        role("publisher", "reply")
        self.assertEqual(store.publications.get(task_id)["status"], "SENDING")
        publisher = role("publisher")
        self.wait_until(lambda: store.publications.get(task_id)["status"] == "PUBLISHED")
        self.assertEqual(len(receiver.receipts[42]), 1)
        self.assertEqual(notify(0), task_id)
        for url in (worker, publisher):
            with self.assertRaises(HTTPError) as ctx_error:
                urlopen(url + "/v1/tasks", timeout=5)
            self.assertEqual(ctx_error.exception.code, 404)
            ctx_error.exception.close()
