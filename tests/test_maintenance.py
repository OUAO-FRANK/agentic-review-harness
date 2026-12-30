"""Upgrade legacy stores and rehearse recovery without touching a live target."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from evoagent.maintenance import backup, restore, status
from evoagent.models import ReviewReport, TaskState, TraceEvent
from evoagent.postgres_store import PostgresTaskStore
from evoagent.schema import VERSION
from evoagent.store import TaskStore, utc_now


def history(store):
    store.create("review", "a/b", 13, {"head_sha": "b"*40}, "team", diff="example diff")
    store.save_checkpoint("review", "group-1", {"observed": 12})
    store.succeed("review", ReviewReport("a/b", 13, "Done", "low"),
                  TraceEvent(3, TaskState.SUCCESS, "Saved", utc_now()), publication={"installation_id": 6})
    job = store.publications.claim(0, 10)
    store.publications.begin_send(job, 2, 10, "receipt-13", ["comment-1"])
    store.publications.finish(job, "PUBLISHED")
    store.audit("team", "fixture", "review.created", "review")
    store.create("queued", "a/b", 14, {}, "team", diff="pending diff", queued=True)


def assert_restored(test, store):
    test.assertEqual(store.get("review", "team")["state"], "SUCCESS")
    test.assertEqual(store.get_task_payload("review"), "example diff")
    test.assertEqual(store.load_checkpoints("review")["group-1"]["state"]["observed"], 12)
    test.assertEqual(store.publications.get("review")["status"], "PUBLISHED")
    with store.publications.connect() as conn:
        receipt = conn.execute("SELECT receipt FROM publication_outbox WHERE task_id='review'").fetchone()
        test.assertEqual(receipt["receipt"], "receipt-13")
    test.assertEqual(store.publications.confirmed_markers("a/b", 13, "team"), {"comment-1"})
    test.assertEqual(store.list_audit("team")[0]["action"], "review.created")
    test.assertEqual(store.get_task_payload("queued"), "pending diff")
    test.assertIsNone(store.get("after-backup", "team"))


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "reviews.sqlite"
        self.destination = self.root / "recovery"
        self.target = self.root / "restored.sqlite"

    def test_legacy_state_upgrades_once_and_future_version_is_refused(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""CREATE TABLE tasks(id TEXT PRIMARY KEY,state TEXT NOT NULL,repository TEXT NOT NULL,
                pull_request INTEGER,input_json TEXT NOT NULL,report_json TEXT,error TEXT,created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)""")
            conn.execute("INSERT INTO tasks VALUES('old','PENDING','a/b',5,'{}',NULL,NULL,?,?)",
                         (utc_now(),utc_now()))
        self.assertEqual(status(self.db)["schema_version"], 0)
        original = TaskStore(str(self.db))
        self.assertEqual(original.get("old")["tenant_id"], "default")
        meta = status(self.db)
        self.assertEqual(meta["schema_version"], VERSION)
        TaskStore(str(self.db))
        self.assertEqual(status(self.db), meta)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE schema_migrations SET version=? WHERE version=?", (VERSION+1, VERSION))
        with self.assertRaisesRegex(ValueError, "newer"):
            TaskStore(str(self.db))

    def test_interrupted_bootstrap_leaves_no_partial_migration_and_restart_is_serialized(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        with patch("evoagent.schema.finish", side_effect=RuntimeError("interrupted migration")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                TaskStore(str(self.db))
        self.assertEqual(status(self.db)["tables"], 0)
        with ThreadPoolExecutor(4) as workers:
            reopened = list(workers.map(lambda _: TaskStore(str(self.db)), range(4)))
        self.assertEqual(len(reopened), 4)
        self.assertEqual(status(self.db)["schema_version"], VERSION)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0], VERSION)
            self.assertIn("idx_latest_pr", {row[1] for row in conn.execute("PRAGMA index_list(tasks)")})

    def test_backup_is_consistent_and_restore_is_exclusive(self):
        original = TaskStore(str(self.db))
        history(original)
        snapshot = backup(self.destination, self.db)
        self.assertEqual(snapshot["backend"], "sqlite")
        self.assertEqual(snapshot["schema_version"], VERSION)
        self.assertNotIn("diff", json.dumps(snapshot))
        original.create("after-backup", "a/b", 15, {}, "team")
        summary = restore(self.destination, self.target)
        self.assertEqual(summary["tasks"], 2)
        self.assertGreaterEqual(summary["recovery_ms"], 0)
        assert_restored(self, TaskStore(str(self.target)))
        self.assertIsNotNone(original.get("after-backup", "team"))
        with self.assertRaises(FileExistsError):
            backup(self.destination, self.db)
        with self.assertRaises(FileExistsError):
            restore(self.destination, self.db)
        with (self.destination / "database.sqlite").open("ab") as handle:
            handle.write(b"damaged")
        with self.assertRaisesRegex(ValueError, "integrity"):
            restore(self.destination, self.root/"invalid.sqlite")
        self.assertFalse((self.root/"invalid.sqlite").exists())

    def test_busy_wal_backup_keeps_its_original_snapshot_while_writes_continue(self):
        from unittest.mock import patch

        TaskStore(str(self.db))
        connect = sqlite3.connect
        with closing(connect(self.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            with writer:
                writer.execute("CREATE TABLE activity (payload BLOB)")
                writer.execute("INSERT INTO activity VALUES (zeroblob(2097152))")

            class BusySource(sqlite3.Connection):
                def backup(self, target, **kwargs):
                    writes = 0

                    def commit_between_steps(status, remaining, total):
                        nonlocal writes
                        if remaining and writes < 3:
                            with writer:
                                writer.execute("INSERT INTO activity VALUES (NULL)")
                            writes += 1

                    return super().backup(target, progress=commit_between_steps, **kwargs)

            def open_for_backup(*args, **kwargs):
                return connect(*args, factory=BusySource, **kwargs)

            with patch("evoagent.maintenance.sqlite3.connect", side_effect=open_for_backup):
                backup(self.destination, self.db)
            self.assertEqual(writer.execute("SELECT COUNT(*) FROM activity").fetchone()[0], 4)
        restore(self.destination, self.target)
        with closing(connect(self.target)) as restored:
            self.assertEqual(restored.execute("SELECT COUNT(*) FROM activity").fetchone()[0], 1)

    def test_status_does_not_create_or_migrate_a_missing_database(self):
        with self.assertRaises(FileNotFoundError):
            status(self.db)
        self.assertFalse(self.db.exists())

    @unittest.skipUnless(os.environ.get("DIFFLEDGER_TEST_RESTORE_DSN") and
                         os.environ.get("DIFFLEDGER_TEST_POSTGRES_DSN"), "requires a separate, empty restore DB")
    def test_postgres_native_backup_roundtrip_into_empty_database(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        schema = "rehearsal_" + uuid4().hex
        dsn = os.environ["DIFFLEDGER_TEST_POSTGRES_DSN"]
        with psycopg.connect(dsn) as admin:
            admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        src = make_conninfo(dsn, options="-csearch_path=" + schema)
        target = make_conninfo(os.environ["DIFFLEDGER_TEST_RESTORE_DSN"], options="-csearch_path=" + schema)
        with closing(PostgresTaskStore(src)) as original:
            history(original)
            snapshot = backup(self.destination, database_url=src)
            self.assertEqual(snapshot["backend"], "postgres")
            original.create("after-backup", "a/b", 15, {}, "team")
            with self.assertRaisesRegex(ValueError, "empty"):
                restore(self.destination, database_url=src)
        # Exercise the same path as the pre-existing public schema of a fresh database.
        with psycopg.connect(target) as admin:
            admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        result = restore(self.destination, database_url=target)
        self.assertEqual(result["schema_version"], VERSION)
        self.assertEqual(result["tasks"], 2)
        with closing(PostgresTaskStore(target)) as recovered:
            assert_restored(self, recovered)
            recovered.audit("team", "ops", "restore", "check")
            self.assertEqual(recovered.list_audit("team")[0]["action"], "restore")
        with psycopg.connect(target) as conn:
            conn.execute("UPDATE schema_migrations SET version=%s WHERE version=%s", (VERSION+1, VERSION))
        with self.assertRaisesRegex(ValueError, "newer"):
            PostgresTaskStore(target)
