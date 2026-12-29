import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from evoagent.service import ReviewService
from test_operations import local_settings
from test_diagnostics import SHA, DIFF, sarif


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        policy = root / "policy.json"
        policy.write_text(json.dumps({"tenants":{"t":{"rules":{"allow_export":True,"retention_days":1,
                                                              "local_only":["internal/**"]}}}}))
        self.service = ReviewService(local_settings(root, review_engine="local", policy_file=str(policy)))
        self.addCleanup(self.service.close)
        self.store = self.service.store

    def review(self, tenant="t"):
        return self.service.create_review("org/app", DIFF, 8, tenant_id=tenant, head_sha=SHA, base_sha="b"*40,
                                          sarif=sarif())

    def test_minimal_export_has_no_source_and_is_audited(self):
        review = self.review()
        key = review["task_id"]
        bundle = self.service.export_review("t", "operator", key)
        self.assertEqual(bundle["revision"]["head_sha"], SHA)
        self.assertNotIn("calculate()", json.dumps(bundle))
        self.assertNotIn("Argument needed", json.dumps(bundle))
        self.assertNotIn("installation_id", json.dumps(bundle))
        action, = self.store.list_audit("t")
        self.assertEqual((action["action"], action["resource"]), ("review.export", key))
        with self.assertRaises(PermissionError):
            self.service.export_review("other", "operator", key)
        with self.assertRaises(PermissionError):
            self.service.export_review("other", "operator", self.review("other")["task_id"])

    def test_retention_preview_and_expiry_preserve_decision_metadata_and_tenant_boundary(self):
        review = self.review()
        key = review["task_id"]
        foreign = self.review("other")["task_id"]
        self.service.record_feedback(key, "fixed", review["report"]["findings"][0], "calculate()", "t")
        self.assertTrue(self.store.load_checkpoints(key))
        now = time.time()+2*86400
        preview = self.service.retention("t", "operator", now=now)
        self.assertEqual(preview["eligible"], 1)
        self.assertEqual(self.store.get_task_payload(key), DIFF)
        action = self.service.retention("t", "operator", now=now, apply=True)
        self.assertEqual(action["expired"], 1)
        self.assertTrue(self.store.get(key)["report"]["execution"]["expired"])
        self.assertEqual(self.store.get(key)["report"]["execution"]["revision"]["head_sha"], SHA)
        self.assertFalse(self.store.get_task_payload(key))
        history = self.store.finding_states.load("t", "org/app", 8)
        self.assertTrue(history)
        self.assertNotIn("Argument needed", json.dumps(history))
        self.assertNotIn("app.py", json.dumps(history))
        self.assertNotIn("calculate()", json.dumps(self.store.load_checkpoints(key)))
        self.assertNotIn("calculate()", json.dumps(self.store.inbox.labels("t")))
        self.assertNotIn("calculate()", json.dumps(self.store.get(key)))
        self.assertEqual(self.store.get_task_payload(foreign), DIFF)
        self.assertEqual(self.service.retention("t", "operator", now=now)["eligible"], 0)
        with self.assertRaises(ValueError):
            self.service.record_feedback(key, "missed_issue", None, "missing", "t")

    def test_local_only_source_cannot_create_outbound_publications(self):
        diff = DIFF.replace("app.py", "internal/app.py")
        self.store.create("private", "org/app", 8, {"head_sha": SHA}, "t", diff=diff)
        self.service._execute_review(self.store.get("private"), diff, span_name="local",
                                     publication={"installation_id": 123})
        with self.store._connection() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM publication_outbox").fetchone())
        self.assertFalse(self.store.updates.for_task("private", "t"))

    def test_expired_revision_is_replaced_and_never_becomes_a_clean_check(self):
        from evoagent.github_updates import check_preview
        from evoagent.models import ReviewReport, TraceEvent, TaskState
        from evoagent.store import utc_now
        revision = ("b"*40, SHA)
        create = lambda: self.service._create_deferred_task(
            "org/app", 6, "github-webhook", "t", {"github_revision": list(revision)}, revision=revision)
        first, _ = create()
        self.store.succeed(first, ReviewReport("org/app", 6, "No findings", "low",
            execution={"coverage":{"status":"complete"}}),
            TraceEvent(3, TaskState.SUCCESS, "Saved", utc_now()))
        with self.store._connection() as conn:
            conn.execute("UPDATE review_dispatch SET status='done' WHERE task_id=?", (first,))
        self.assertEqual(self.service.retention("t", "ops", now=time.time()+2e5, apply=True)["expired"], 1)
        self.assertEqual(check_preview(self.store.get(first))["conclusion"], "neutral")
        with self.assertRaises(ValueError):
            self.service.resume_task(first, "t")
        second, created = create()
        self.assertTrue(created)
        self.assertNotEqual(first, second)
        self.assertEqual(create(), (second, False))

    def test_active_delivery_and_pending_request_must_not_expire(self):
        with patch.object(self.service.queue, "submit"):
            first = self.service.enqueue_review("org/app", DIFF, 2, tenant_id="t")
        result = self.service.retention("t", "operator", now=time.time()+1e6, apply=True)
        self.assertEqual(result["expired"], 0)
        self.assertEqual(self.store.get_task_payload(first["task_id"]), DIFF)
