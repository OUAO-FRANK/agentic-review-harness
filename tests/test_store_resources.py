import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from evoagent.models import Finding, ReviewReport, Severity, TaskState, TraceEvent
from evoagent.store import TaskStore, utc_now


class TaskStoreResourceTests(unittest.TestCase):
    def test_task_history_uses_indexes_for_existing_databases(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "review.db")
            store = TaskStore(path)
            store.create("task", "org/repo", 7, {}, "team")
            store.transition("task", TraceEvent(1, TaskState.PLANNING, "Start", utc_now()))
            store.record_agent_message("task", {"sender": "lead", "recipient": "worker", "kind": "request"})
            original = store.get("task", "team")

            with store._connection() as conn:
                conn.execute("DROP INDEX IF EXISTS idx_trace_events_task_id")
                conn.execute("DROP INDEX IF EXISTS idx_agent_messages_task_id")

            upgraded = TaskStore(path)
            with upgraded._connection() as conn:
                for table in ("trace_events", "agent_messages"):
                    query = f"EXPLAIN QUERY PLAN SELECT created_at FROM {table} WHERE task_id=? ORDER BY id"
                    [plan] = conn.execute(query, ("task",)).fetchall()
                    self.assertIn(f"USING INDEX idx_{table}_task_id", plan["detail"])
            self.assertEqual(original, upgraded.get("task", "team"))

    def test_legacy_unscoped_finding_rows_are_not_adopted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "old.db")
            conn = sqlite3.connect(path)
            try:
                conn.execute(
                    "CREATE TABLE finding_states (repository TEXT, pull_request INTEGER, "
                    "finding_id TEXT, state_json TEXT, updated_at TEXT)"
                )
                conn.execute("INSERT INTO finding_states VALUES ('org/repo', 7, 'old', '{}', '')")
                conn.commit()
                self.assertEqual({}, TaskStore(path).load_finding_states("org/repo", 7))
                self.assertEqual(1, conn.execute("SELECT count(*) FROM finding_states").fetchone()[0])
            finally:
                conn.close()

    def test_report_write_failure_rolls_back_finding_state(self):
        with tempfile.TemporaryDirectory() as folder:
            store = TaskStore(os.path.join(folder, "review.db"))
            store.create("task", "org/repo", 7, {}, "team")
            finding = Finding(
                "TOTAL", Severity.LOW, "Unexpected total", "Expected a calculated value",
                "app.py", 1, "total = 1", "", "",
            )
            report = ReviewReport("org/repo", 7, "One finding", "low", [finding])
            event = TraceEvent(1, TaskState.SUCCESS, "Review completed", utc_now())
            with mock.patch.object(report, "to_dict", side_effect=ValueError("serialization failed")):
                with self.assertRaisesRegex(ValueError, "serialization failed"):
                    store.succeed("task", report, event, finding_head="head")
            self.assertEqual("PENDING", store.get("task", "team")["state"])
            self.assertEqual({}, store.load_finding_states("org/repo", 7, tenant_id="team"))
    def test_finding_state_round_trips_and_updates_by_stable_identity(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            store = TaskStore(path)
            state = {"finding_id": "finding-1", "status": "ACTIVE", "reopen_count": 0}
            store.save_finding_state("org/repo", 12, state)
            self.assertEqual(
                {"finding-1": state}, store.load_finding_states("org/repo", 12)
            )
            updated = dict(state, status="RESOLVED", head_sha="b" * 40)
            store.save_finding_state("org/repo", 12, updated)
            self.assertEqual(
                {"finding-1": updated}, store.load_finding_states("org/repo", 12)
            )
            self.assertEqual({}, store.load_finding_states("other/repo", 12))
        finally:
            os.remove(path)

    def test_connections_are_closed_after_each_operation(self) -> None:
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        connections = []
        real_connect = sqlite3.connect

        def tracked_connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connections.append(connection)
            return connection

        try:
            with mock.patch("evoagent.store.sqlite3.connect", side_effect=tracked_connect):
                store = TaskStore(path)
                store.get("missing-task")

            self.assertEqual(len(connections), 2)
            for connection in connections:
                with self.assertRaises(sqlite3.ProgrammingError):
                    connection.execute("SELECT 1")
        finally:
            for connection in connections:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
            if os.path.exists(path):
                os.remove(path)


if __name__ == "__main__":
    unittest.main()
