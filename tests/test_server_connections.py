"""Runtime SQLite handles have one borrower at a time, including the dispatch thread."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from evoagent.service import ReviewService
from evoagent.store import TaskStore
from test_operations import local_settings


class ServerConnections(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = str(self.root / "service.sqlite")

    def test_one_shot_review_borrows_handles_only_until_the_review_finishes(self):
        service = ReviewService(local_settings(self.root, review_engine="local"))
        self.addCleanup(service.close)
        db = service.store
        diff = "--- a/unit.py\n+++ b/unit.py\n@@ -1 +1 @@\n-n = 1\n+n = 2\n"
        db.create("direct", "a/b", 1, {}, diff=diff)
        task = db.get("direct")
        opened = []
        connect = sqlite3.connect

        def track(*args, **kwargs):
            conn = connect(*args, **kwargs)
            opened.append(conn)
            return conn

        with patch("evoagent.store.sqlite3.connect", side_effect=track):
            service._execute_review(task, diff, span_name="review")
        self.assertEqual(db.get("direct")["state"], "SUCCESS")
        self.assertGreater(len(opened), 0)
        self.assertLessEqual(len(opened), 2)
        for conn in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_overlapping_review_scopes_survive_a_peer_failure_and_do_not_close_a_server(self):
        db = TaskStore(self.path)
        self.addCleanup(db.close)
        with db.review_session():
            with db._connection() as first:
                first.execute("SELECT 1")
            with self.assertRaisesRegex(ValueError, "failed review"):
                with db.review_session():
                    raise ValueError("failed review")
            with db._connection() as same:
                self.assertIs(first, same)
        with self.assertRaises(sqlite3.ProgrammingError):
            first.execute("SELECT 1")
        db.start()
        with db.review_session(), db._connection() as server:
            server.execute("SELECT 1")
        with db._connection() as reused:
            self.assertIs(server, reused)

    def test_empty_reconciliation_poll_does_not_request_the_sqlite_write_lock(self):
        store = TaskStore(self.path)
        self.addCleanup(store.close)
        store.start()
        with store._connection() as borrowed:
            borrowed.execute("PRAGMA busy_timeout=50")
        with closing(sqlite3.connect(self.path)) as other:
            other.execute("BEGIN IMMEDIATE")
            self.assertIsNone(store.dispatch.reserve(20))
            other.rollback()
        store.create("queued", "a/b", 4, {}, queued=True)
        self.assertEqual(store.dispatch.reserve(20)["task_id"], "queued")

    def test_server_reuses_handles_across_requests_then_releases_every_file(self):
        service = ReviewService(local_settings(self.root, review_engine="local"))
        self.addCleanup(service.close)
        handles = []
        connect = sqlite3.connect

        def track(*args, **kwargs):
            conn = connect(*args, **kwargs)
            handles.append(conn)
            return conn

        diff = "--- a/rates.py\n+++ b/rates.py\n@@ -1 +1 @@\n-count = 4\n+count = 6\n"
        with patch("evoagent.store.sqlite3.connect", side_effect=track):
            service.start()
            for i in range(8):
                result = service.create_review("shop/rates", diff, i+1)
                self.assertEqual(result["state"], "SUCCESS")
                self.assertEqual(service.store.get(result["task_id"])["state"], "SUCCESS")
        service.close()
        self.assertGreater(len(handles), 0)
        self.assertLessEqual(len(handles), 2)
        for conn in handles:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_separate_borrowers_cannot_commit_or_read_an_unfinished_write(self):
        store = TaskStore(self.path)
        self.addCleanup(store.close)
        store.start()
        store.start()
        written, release = Event(), Event()

        def write():
            with self.assertRaisesRegex(RuntimeError, "abort transaction"):
                with store._connection() as db:
                    db.execute("UPDATE tasks SET state='FAILED' WHERE id='demo'")
                    written.set()
                    self.assertTrue(release.wait(5))
                    raise RuntimeError("abort transaction")

        store.create("demo", "a/b", 1, {}, "tenant")
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(write)
            try:
                self.assertTrue(written.wait(5))
                other = pool.submit(store.get, "demo", "tenant")
                self.assertEqual(other.result(timeout=3)["state"], "PENDING")
            finally:
                release.set()
            pending.result(timeout=5)
        self.assertEqual(store.get("demo", "tenant")["state"], "PENDING")
        self.assertIsNone(store.get("demo", "unrelated"))
        with store._connection() as db:
            self.assertFalse(db.in_transaction)

    def test_closed_or_failed_connection_does_not_poison_future_borrowers(self):
        store = TaskStore(self.path)
        self.addCleanup(store.close)
        store.start()
        with self.assertRaises(sqlite3.ProgrammingError):
            with store._connection() as db:
                db.close()
        with patch.object(store, "_connect", side_effect=sqlite3.OperationalError("disk busy")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk busy"):
                store.get("unavailable")
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(store.get, ["missing"] * 40))
        self.assertEqual(results, [None] * 40)

    def test_shutdown_closes_outstanding_handles_on_return_and_preserves_journal_mode(self):
        store = TaskStore(self.path)
        with closing(sqlite3.connect(self.path)) as conn:
            initial = conn.execute("PRAGMA journal_mode").fetchone()[0]
        store.start()
        with store._connection() as borrowed:
            self.assertEqual(borrowed.execute("PRAGMA journal_mode").fetchone()[0], initial)
            self.assertGreaterEqual(borrowed.execute("PRAGMA synchronous").fetchone()[0], 2)
            store.close()
            self.assertEqual(borrowed.execute("SELECT 1").fetchone()[0], 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            borrowed.execute("SELECT 1")
        store.close()
