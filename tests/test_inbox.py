import tempfile
from pathlib import Path
import unittest
from concurrent.futures import ThreadPoolExecutor

from evoagent.models import ReviewReport, TaskState, TraceEvent
from evoagent.service import ReviewService
from evoagent.store import utc_now
from test_operations import local_settings
from test_diagnostics import DIFF, SHA, sarif


def undecided(store, key, tenant, head=SHA, pr=4):
    report = ReviewReport("team/app", pr, "partial", "unknown")
    report.execution = {"revision": {"head_sha": head, "diff_sha256": "1"*64},
                        "candidates": [{"status": "needs-review", "reason": "needs caller",
                                        "missing": ["caller_line"],
                                        "raw": {"title": "Empty argument", "path": "app.py", "line": 1}}]}
    store.create(key, "team/app", pr, {"head_sha": head}, tenant, diff=DIFF)
    store.succeed(key, report, TraceEvent(1, TaskState.SUCCESS, "ok", utc_now()))
    return report


class InboxTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = ReviewService(local_settings(root, review_engine="local"))
        self.addCleanup(self.service.close)
        self.store = self.service.store

    def test_unfinished_evidence_is_actionable_after_restart(self):
        report = undecided(self.store, "r1", "team")
        case_id, = report.execution["case_ids"]
        later = type(self.store)(self.store.path)
        case, = later.inbox.list_cases("team")
        self.assertEqual(case["id"], case_id)
        self.assertEqual(case["missing"], ["caller_line"])
        self.assertNotIn("private", str(case))
        self.assertFalse(later.inbox.list_cases("other"))
        for action in ["claim", "defer", "accept"]:
            later.inbox.act("team", case_id, "ava", action, "checked the actual call", SHA, key=action)
        repeated = later.inbox.act("team", case_id, "ava", "accept", "checked the actual call", SHA, key="accept")
        self.assertEqual(repeated["state"], "accepted")
        self.assertEqual(repeated["owner"], "ava")
        self.assertEqual([row["action"] for row in repeated["history"]], ["claim", "defer", "accept"])
        self.assertFalse(later.inbox.list_cases("team", active=True))
        self.assertEqual(later.get("r1")["state"], "SUCCESS")
        self.assertFalse(later.get("r1")["report"]["findings"])

    def test_conflicting_ownership_stale_heads_and_missing_close_reasons(self):
        case_id, = undecided(self.store, "r1", "team").execution["case_ids"]
        inbox = self.store.inbox
        with self.assertRaises(PermissionError):
            inbox.act("other", case_id, "ava", "claim", "", SHA)
        inbox.act("team", case_id, "ava", "claim", "", SHA)
        with self.assertRaises(PermissionError):
            inbox.act("team", case_id, "ben", "accept", "ok", SHA)
        with self.assertRaises(ValueError):
            inbox.act("team", case_id, "ava", "reject", " ", SHA)
        with self.assertRaisesRegex(ValueError, "revision"):
            inbox.act("team", case_id, "ava", "reject", "ok", "c"*40)
        undecided(self.store, "r2", "team", "b"*40)
        with self.assertRaisesRegex(ValueError, "stale"):
            inbox.act("team", case_id, "ava", "reject", "ok", SHA)

    def test_new_revision_hides_stale_cases_from_counts_and_paged_inbox(self):
        inbox = self.store.inbox
        first, = undecided(self.store, "old", "team").execution["case_ids"]
        inbox.act("team", first, "ava", "claim", "", SHA)
        current, = undecided(self.store, "new", "team", "b"*40).execution["case_ids"]
        self.assertEqual(1, inbox.counts("team")["active"])
        self.assertEqual([current], [c["id"] for c in inbox.list_cases("team", active=True, limit=1)])
        inbox.act("team", current, "ava", "accept", "confirmed", "b"*40)
        self.assertFalse(inbox.list_cases("team", active=True))
        self.assertEqual(0, inbox.counts("team")["active"])
        history, = inbox.list_cases("team", task_id="old")
        self.assertEqual("claim", history["history"][0]["action"])

    def test_late_shadow_cannot_replace_the_newer_primary_revision(self):
        db = self.store
        db.create("a", "team/app", 4, {"head_sha": SHA, "shadow_task_id": "replay",
                                       "shadow_release": {}}, "team", diff=DIFF)
        current, = undecided(db, "b", "team", "b"*40).execution["case_ids"]
        old = ReviewReport("team/app", 4, "partial", "unknown", execution={
            "candidates": [{"status": "needs-review", "reason": "needs caller", "raw": {}}],
        })
        # Finishing the older review inserts its shadow after the new head.
        db.succeed("a", old, TraceEvent(1, TaskState.SUCCESS, "ok", "2100-01-01T00:00:00+00:00"))
        self.assertEqual(db.get("replay")["input"]["shadow_of"], "a")
        stale, = old.execution["case_ids"]
        active = db.inbox.list_cases("team", active=True, limit=1)
        self.assertEqual([c["id"] for c in active], [current])
        with self.assertRaisesRegex(ValueError, "stale"):
            db.inbox.act("team", stale, "ava", "claim", "", SHA)
        db.inbox.act("team", current, "ava", "accept", "verified", "b"*40)
        self.assertEqual(db.inbox.counts("team")["active"], 0)

    def test_one_of_two_operators_claims_a_case(self):
        case_id, = undecided(self.store, "r1", "team").execution["case_ids"]

        def claim(who):
            try:
                self.store.inbox.act("team", case_id, who, "claim", "", SHA)
                return 1
            except PermissionError:
                return 0
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(claim, ["ava", "ben"])), 1)

    def review(self, pr=5):
        return self.service.create_review("team/app", DIFF, pr, tenant_id="team", base_sha="b"*40,
                                          head_sha=SHA, sarif=sarif())

    def test_feedback_is_linked_and_quarantined_until_adjudication(self):
        review = self.review()
        task = review["task_id"]
        finding, = review["report"]["findings"]
        finding_id = finding["gate"]["finding_id"]
        self.service.record_feedback(task, "false_positive", finding, "test fixture", "team", actor="ada")
        feedback, = self.store.inbox.labels("team")
        self.assertEqual(feedback["head_sha"], SHA)
        self.assertEqual(feedback["finding_id"], finding_id)
        self.assertEqual(feedback["state"], "pending")
        self.assertFalse(self.store.list_failure_cases(True, 10, "team"))
        self.assertFalse(self.store.inbox.labels("someone-else"))
        with self.assertRaises(ValueError):
            self.service.record_feedback(task, "false_positive", dict(finding, path="stale.py"), "x", "team")
        with self.assertRaises(PermissionError):
            self.store.inbox.adjudicate("wrong", feedback["id"], "curator", True, "reviewed")
        decided = self.store.inbox.adjudicate("team", feedback["id"], "curator", True, "reviewed")
        self.assertEqual(decided["state"], "approved")
        self.assertIn(decided["split"], ("development", "control", "holdout"))
        self.assertEqual(len(self.store.list_failure_cases(True, 10, "team")),
                         int(decided["split"] == "development"))
        with self.assertRaises(ValueError):
            self.store.inbox.adjudicate("team", feedback["id"], "curator", False, "changed mind")

    def test_revisions_of_one_pr_remain_in_one_split_and_rejected_labels_never_train(self):
        first = self.review()
        second = self.review()
        for task in (first, second):
            self.service.record_feedback(task["task_id"], "missed_issue",
                                         {"path": "app.py", "line": 1}, "missed missing arg", "team")
        labels = self.store.inbox.labels("team")
        self.assertEqual(len(labels), 2)
        self.assertEqual(len({label["split"] for label in labels}), 1)
        for label in labels:
            self.store.inbox.adjudicate("team", label["id"], "curator", False, "duplicate")
        self.assertFalse(self.store.list_failure_cases(True, 10, "team"))
