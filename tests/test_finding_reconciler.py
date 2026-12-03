import unittest
import os
import tempfile
from types import SimpleNamespace

from evoagent.review.reconciler import FindingReconciler
from evoagent.store import TaskStore


def finding(title, line=4, rule_id="SQL-INJECTION"):
    return SimpleNamespace(
        title=title, line=line, path="src/db.py", rule_id=rule_id, cwe="CWE-89",
    )


class FindingReconcilerTests(unittest.TestCase):
    def test_persisted_lifecycle_is_isolated_by_tenant(self):
        with tempfile.TemporaryDirectory() as folder:
            store = TaskStore(os.path.join(folder, "review.db"))
            reconciler = FindingReconciler(store)
            reconciler.reconcile("org/repo", 7, "head-1", [finding("Tenant A finding")], tenant_id="a")
            empty = reconciler.reconcile("org/repo", 7, "head-2", [], tenant_id="b")
            self.assertEqual([], empty)
            states = store.load_finding_states("org/repo", 7, tenant_id="a")
            self.assertEqual(["ACTIVE"], [item["status"] for item in states.values()])

    def test_wording_change_keeps_identity_and_active_state(self):
        reconciler = FindingReconciler()
        first = reconciler.reconcile("repo", 7, "head-1", [finding("Unsafe query")])
        second = reconciler.reconcile("repo", 7, "head-2", [finding("SQL injection risk")])
        self.assertEqual(first[0]["finding_id"], second[0]["finding_id"])
        self.assertEqual("ACTIVE", second[0]["status"])

    def test_missing_finding_resolves_and_later_reappears(self):
        reconciler = FindingReconciler()
        first = reconciler.reconcile("repo", 7, "head-1", [finding("Unsafe query")])
        resolved = reconciler.reconcile("repo", 7, "head-2", [])
        reopened = reconciler.reconcile("repo", 7, "head-3", [finding("Unsafe query")])
        self.assertEqual(first[0]["finding_id"], resolved[0]["finding_id"])
        self.assertEqual("RESOLVED", resolved[0]["status"])
        self.assertEqual("REOPENED", reopened[0]["status"])
        self.assertEqual(1, reopened[0]["reopen_count"])

    def test_lifecycle_survives_reconciler_restart(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            store = TaskStore(path)
            first = FindingReconciler(store)
            finding_id = first.reconcile(
                "repo", 7, "head-1", [finding("Unsafe query")]
            )[0]["finding_id"]
            FindingReconciler(store).reconcile("repo", 7, "head-2", [])
            reopened = FindingReconciler(store).reconcile(
                "repo", 7, "head-3", [finding("Changed wording")]
            )[0]
            self.assertEqual(finding_id, reopened["finding_id"])
            self.assertEqual("REOPENED", reopened["status"])
            self.assertEqual(1, reopened["reopen_count"])
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
