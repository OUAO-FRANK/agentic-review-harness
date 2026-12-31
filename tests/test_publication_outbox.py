import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

from evoagent.models import Finding, ReviewReport, Severity, TaskState, TraceEvent
from evoagent.publication_outbox import PublicationWorker
from evoagent.store import TaskStore, utc_now


DIFF = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+total = 1\n"
REVISION = {"base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}


class Remote:
    def __init__(self):
        self.reviews = []
        self.writes = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.timeout = False
        self.visible = True

    def get_pull_request(self, _repository, _number):
        return REVISION

    def fetch_diff(self, _url):
        return DIFF

    def list_reviews(self, _repository, _number):
        return self.reviews.copy() if self.visible else []

    def list_review_comments(self, _repository, _number):
        return [comment for review in self.list_reviews(None, None) for comment in review["comments"]]

    def create_review(self, _repository, _number, payload):
        self.writes += 1
        self.entered.set()
        if not self.release.wait(5):
            raise AssertionError("test did not release the remote write")
        self.reviews.append(payload)
        if self.timeout:
            raise TimeoutError("response lost")


class OutboxTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name, "tasks.db"))
        self.store = TaskStore(self.path)
        self.remote = Remote()
        self.now = 100
        self.open_store = lambda: TaskStore(self.path)

    def enqueue(self, task_id, number=1):
        self.store.create(task_id, "org/repo", number, {})
        self.store.save_task_payload(task_id, DIFF)
        report = ReviewReport("org/repo", number, "One finding", "low")
        report.findings.append(Finding(
            "TOTAL", Severity.LOW, "Unexpected total", "Expected a calculated value",
            "app.py", 1, "total = 1", "", "",
        ))
        self.store.succeed(
            task_id, report, TraceEvent(1, TaskState.SUCCESS, "Review completed", utc_now()),
            publication={"installation_id": None},
        )

    def worker(self):
        return PublicationWorker(
            self.open_store(), lambda _installation: self.remote,
            clock=lambda: self.now, lease_seconds=10,
        )

    def test_concurrent_workers_share_pr_scope_across_connections(self):
        self.enqueue("a")
        self.enqueue("b")
        left, right = self.worker(), self.worker()
        self.remote.release.clear()
        with ThreadPoolExecutor() as pool:
            first = pool.submit(left.run_one)
            try:
                self.assertTrue(self.remote.entered.wait(5))
                self.assertFalse(right.run_one())
            finally:
                self.remote.release.set()
            self.assertTrue(first.result(timeout=5))
        self.assertTrue(right.run_one())
        self.assertEqual(1, self.remote.writes)
        self.assertEqual(1, len(self.remote.reviews[0]["comments"]))

    def test_definite_rate_limit_is_retried_after_restart(self):
        self.enqueue("a")
        real_post = self.remote.create_review
        with patch.object(
            self.remote, "create_review",
            side_effect=[HTTPError("http://example.test", 429, "rate limited", {}, None), None],
        ) as send:
            self.assertTrue(self.worker().run_one())
            self.assertEqual("PENDING", self.store.publications.get("a")["status"])
            self.assertFalse(self.worker().run_one())
            self.now += 31
            send.side_effect = real_post
            self.assertTrue(self.worker().run_one())
            self.assertEqual(2, send.call_count)
        self.assertEqual("PUBLISHED", self.store.publications.get("a")["status"])
        self.assertEqual(1, self.remote.writes)

    def test_enqueue_failure_rolls_back_review_success_and_trace(self):
        self.store.create("a", "org/repo", 1, {})
        report = ReviewReport("org/repo", 1, "One finding", "low")
        with patch.object(self.store.publications, "enqueue", side_effect=RuntimeError("write failed")):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                self.store.succeed(
                    "a", report, TraceEvent(1, TaskState.SUCCESS, "Review completed", utc_now()),
                    publication={"installation_id": None},
                )
        task = self.open_store().get("a")
        self.assertEqual("PENDING", task["state"])
        self.assertIsNone(task["report"])
        self.assertEqual([], task["trace"])
        self.assertIsNone(self.store.publications.get("a"))

    def test_expired_lease_fences_previous_owner(self):
        self.enqueue("a")
        first = self.store.publications.claim(self.now, 10)
        self.now += 11
        second = self.open_store().publications.claim(self.now, 10)
        self.assertNotEqual(first["owner"], second["owner"])
        self.assertFalse(self.store.publications.begin_send(first, self.now, 10, "old", []))
        self.assertTrue(self.store.publications.begin_send(second, self.now, 10, "new", []))

    def test_another_pr_can_publish_while_one_pr_is_leased(self):
        self.enqueue("a", number=1)
        self.enqueue("b", number=2)
        self.assertEqual("a", self.store.publications.claim(self.now, 10)["task_id"])
        self.assertTrue(self.worker().run_one())
        self.assertEqual("LEASED", self.store.publications.get("a")["status"])
        self.assertEqual("PUBLISHED", self.store.publications.get("b")["status"])

    def test_pre_upgrade_send_is_scoped_to_its_original_revision(self):
        self.enqueue("legacy")
        self.store.update_task_input("legacy", {"github_revision": ["a"*40, "b"*40]})
        outbox = self.store.publications
        job = outbox.claim(self.now, 10)
        outbox.begin_send(job, self.now, 10, "receipt", [])
        outbox.finish(job, "UNCERTAIN")
        self.assertTrue(outbox.uncertain("org/repo", 1, "b"*40, "default"))
        self.assertFalse(outbox.uncertain("org/repo", 1, "c"*40, "default"))

    def test_missing_receipt_releases_new_revision_but_never_resends_same_commit(self):
        self.enqueue("a")
        self.remote.timeout = True
        self.remote.visible = False
        self.worker().run_one()
        self.remote.timeout = False
        for _ in range(3):
            self.now += 31
            self.worker().run_one()
        self.assertEqual("UNCERTAIN", self.store.publications.get("a")["status"])
        self.enqueue("same")
        self.assertTrue(self.worker().run_one())
        self.assertEqual(1, self.remote.writes)
        self.assertEqual("SKIPPED", self.store.publications.get("same")["status"])
        self.enqueue("new")
        self.remote.get_pull_request = lambda *_: dict(REVISION, head={"sha": "c" * 40})
        self.assertTrue(self.worker().run_one())
        self.assertEqual("PUBLISHED", self.store.publications.get("new")["status"])
        self.assertEqual(2, self.remote.writes)

    def test_restart_after_timeout_waits_for_remote_receipt_without_posting_again(self):
        self.enqueue("a")
        self.enqueue("b")
        self.remote.timeout = True
        self.remote.visible = False
        self.assertTrue(self.worker().run_one())
        self.now += 60
        self.assertTrue(self.worker().run_one())
        self.assertFalse(self.worker().run_one())
        self.assertEqual(1, self.remote.writes)

        self.now += 60
        self.remote.visible = True
        self.assertTrue(self.worker().run_one())
        self.assertTrue(self.worker().run_one())
        self.assertEqual(1, self.remote.writes)


if __name__ == "__main__":
    unittest.main()
