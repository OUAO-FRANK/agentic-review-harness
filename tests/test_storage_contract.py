import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from evoagent.models import Finding, ReviewReport, Severity, TaskState, TraceEvent
from evoagent.postgres_store import PostgresTaskStore
from evoagent.store import TaskStore, utc_now

POSTGRES_DSN = os.environ.get("DIFFLEDGER_TEST_POSTGRES_DSN", "")
REVISION = ("a" * 40, "b" * 40)
REPOSITORY = "team/repo"
TENANT = "tenant-a"


class ReviewStorageContract:
    def test_concurrent_creation_reuses_one_revision_and_its_diff(self):
        stores = (self.open_store(), self.open_store())
        start = Barrier(2, timeout=5)

        def create(candidate):
            index, store = candidate
            start.wait()
            return store.create("task", REPOSITORY, 7, {"index": index}, TENANT,
                                revision=REVISION, diff=f"diff-{index}")

        with ThreadPoolExecutor(max_workers=2) as workers:
            created = list(workers.map(create, enumerate(stores)))

        self.assertEqual(1, created.count(True))
        winner = created.index(True)
        self.assertEqual(winner, self.store.get("task", TENANT)["input"]["index"])
        self.assertEqual(f"diff-{winner}", self.store.get_task_payload("task"))
        self.assertIsNone(self.store.get("task", "tenant-b"))

    def test_revision_conflict_rolls_back_a_second_task_and_diff(self):
        self.store.create("first", REPOSITORY, 7, {}, TENANT, revision=REVISION, diff="first diff")

        with self.assertRaises(self.integrity_error):
            self.store.create("second", REPOSITORY, 7, {}, TENANT, revision=REVISION, diff="second diff")

        reopened = self.open_store()
        self.assertIsNone(reopened.get("second", TENANT))
        self.assertIsNone(reopened.get_task_payload("second"))
        self.assertEqual("first diff", reopened.get_task_payload("first"))
        self.assertTrue(reopened.create("other-tenant", REPOSITORY.upper(), 7, {}, "tenant-b", revision=REVISION))

    def test_review_completion_rolls_back_all_writes_if_publication_fails(self):
        self.store.create("task", REPOSITORY, 7, {}, TENANT, revision=REVISION)
        finding = Finding("TOTAL", Severity.LOW, "Unexpected total", "Expected a calculated total",
                          "app.py", 1, "total = 1", "", "")
        report = ReviewReport(REPOSITORY, 7, "One finding", "low", [finding])
        event = TraceEvent(1, TaskState.SUCCESS, "Review completed", utc_now())
        enqueue = self.store.publications.enqueue

        def fail_after_write(*args):
            enqueue(*args)
            raise RuntimeError("outbox write failed")

        with (
            patch.object(self.store.publications, "enqueue", side_effect=fail_after_write),
            self.assertRaisesRegex(RuntimeError, "outbox write failed"),
        ):
            self.store.succeed(
                "task", report, event, finding_head=REVISION[1], publication={"installation_id": 17},
            )

        reopened = self.open_store()
        task = reopened.get("task", TENANT)
        self.assertEqual("PENDING", task["state"])
        self.assertIsNone(task["report"])
        self.assertEqual([], task["trace"])
        self.assertEqual({}, reopened.load_finding_states(REPOSITORY, 7, tenant_id=TENANT))
        self.assertIsNone(reopened.publications.get("task"))

        reopened.succeed("task", report, event, finding_head=REVISION[1], publication={"installation_id": 17})
        self.assertEqual("SUCCESS", self.store.get("task", TENANT)["state"])
        self.assertEqual("PENDING", self.store.publications.get("task")["status"])
        states = self.store.load_finding_states(REPOSITORY, 7, tenant_id=TENANT)
        self.assertEqual(["ACTIVE"], [state["status"] for state in states.values()])
        self.assertEqual({}, self.store.load_finding_states(REPOSITORY, 7, tenant_id="tenant-b"))

    def test_successful_retry_clears_task_error_and_keeps_failure_trace(self):
        self.store.create("task", REPOSITORY, 7, {}, TENANT)
        self.store.fail("task", "temporary failure", TraceEvent(1, TaskState.FAILED, "Temporary failure", utc_now()))
        self.store.succeed("task", ReviewReport(REPOSITORY, 7, "Review complete", "low"),
                           TraceEvent(2, TaskState.SUCCESS, "Review completed", utc_now()))

        saved = self.open_store().get("task", TENANT)
        self.assertEqual("SUCCESS", saved["state"])
        self.assertIsNone(saved["error"])
        self.assertEqual(["FAILED", "SUCCESS"], [event["state"] for event in saved["trace"]])


class SQLiteReviewStorageTests(ReviewStorageContract, unittest.TestCase):
    integrity_error = sqlite3.IntegrityError

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "review.db"
        self.store = self.open_store()

    def open_store(self):
        return TaskStore(str(self.path))


@unittest.skipUnless(POSTGRES_DSN, "set DIFFLEDGER_TEST_POSTGRES_DSN to run PostgreSQL contracts")
class PostgresReviewStorageTests(ReviewStorageContract, unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo

        self.integrity_error = psycopg.IntegrityError
        schema_name = "diffledger_test_" + uuid4().hex
        schema = sql.Identifier(schema_name)
        admin = self.enterContext(psycopg.connect(POSTGRES_DSN, autocommit=True))
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        self.dsn = make_conninfo(POSTGRES_DSN, options=f"-csearch_path={schema_name}")
        self.store = self.open_store()

    def open_store(self):
        store = PostgresTaskStore(self.dsn)
        self.addCleanup(store.close)
        return store

    def test_sequential_transactions_reuse_a_clean_connection(self):
        from psycopg.pq import TransactionStatus

        with self.store._connect() as conn:
            first = conn.info.backend_pid
            conn.execute("SELECT 1")
        with self.store._connect() as conn:
            self.assertEqual(first, conn.info.backend_pid)
            self.assertEqual(TransactionStatus.IDLE, conn.info.transaction_status)
