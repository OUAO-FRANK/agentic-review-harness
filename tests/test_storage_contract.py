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
    def test_late_shadow_does_not_change_the_current_inbox_revision(self):
        from test_inbox import undecided

        undecided(self.store, "first", TENANT, "a"*40)
        fresh = undecided(self.store, "second", TENANT, "b"*40)
        self.store.create("third", "team/app", 4, {"shadow_of": "first", "head_sha": "a"*40}, TENANT)
        peer = self.open_store().inbox
        self.assertEqual(peer.counts(TENANT)["active"], 1)
        self.assertEqual([case["id"] for case in peer.list_cases(TENANT, active=True)], fresh.execution["case_ids"])

    def test_tenant_evolution_preserves_shared_examples_and_prioritizes_new_local_cases(self):
        from evoagent.evolution import EvolutionEngine
        from evoagent.skill_evolution import SkillEvolutionEngine

        engine = EvolutionEngine(self.store)
        before = engine.status()["validation_dataset_fingerprint"]
        diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+count = 1\n"
        engine.add_evaluation_case("new", diff, [])
        self.assertNotEqual(before, engine.status()["validation_dataset_fingerprint"])
        self.assertEqual(before, engine.status(TENANT)["validation_dataset_fingerprint"])
        for i in range(6):
            current = engine.add_evaluation_case(f"case-{i}", diff, [], tenant_id=TENANT)
        selected = self.store.list_evaluation_cases("validation", True, 5, TENANT)
        self.assertEqual([row["name"] for row in selected], [f"case-{i}" for i in range(5, 0, -1)])
        self.assertEqual(engine.status(TENANT)["validation_dataset_fingerprint"],
                         engine._dataset_fingerprint(selected))
        engine.add_evaluation_case("new", diff, [], "holdout", tenant_id=TENANT)
        skills = SkillEvolutionEngine(self.store)
        self.assertEqual(skills.status(tenant_id=TENANT)["holdout_cases"], 3)
        self.assertEqual(skills.status()["holdout_cases"], 2)
        replay = skills.propose("team-review", skills.empty_artifact("team-review"), TENANT)
        self.assertEqual(replay["candidate_holdout"]["cases"], 3)
        self.assertFalse(self.store.list_skill_evolution_runs())
        self.assertEqual(self.store.list_skill_evolution_runs(tenant_id=TENANT)[0]["id"], replay["run_id"])
        run = engine.propose("llm-review", "Review diff JSON severity fix test", tenant_id=TENANT)
        self.assertFalse(self.store.list_evolution_runs())
        self.assertFalse(self.store.update_evolution_run(run["run_id"], "activated", {}))
        stored, = self.store.list_evolution_runs(tenant_id=TENANT)
        self.assertIn(current["id"], stored["metrics"]["reproducibility"]["validation_case_ids"])
        self.assertFalse(engine.rollback("llm-review", 1))
        self.assertTrue(engine.rollback("llm-review", 1, TENANT))
        self.assertEqual(self.store.dashboard_stats("other")["active_skill_versions"], 0)
        self.assertEqual(self.store.dashboard_stats(TENANT)["active_skill_versions"], 1)
        self.store.save_skill_version("llm-review", "local", 1, True)
        peer = self.open_store()
        self.assertEqual(peer.get_active_skill_version("llm-review")["version"], 1)
        self.assertEqual(peer.active_review_prompt(TENANT), ("Review diff JSON severity fix test", {}))
        self.assertEqual(peer.active_review_prompt("default"), ("local", {}))
        self.assertFalse(peer.list_skill_versions("llm-review", "other"))

    def test_joint_checkpoint_rolls_back_both_snapshots_on_interruption(self):
        self.store.create("joint", REPOSITORY, 1, {})
        self.store.save_checkpoint("joint", "lead", {"round": 1})

        # Reject the second row at the database, after writing the first.
        with self.assertRaises(self.integrity_error):
            self.store.save_checkpoints("joint", [
                ("lead", {"round": 2}, "in_progress"), ("group", {}, None),
            ], attempt=2)
        previous = self.store.load_checkpoints("joint")
        self.assertEqual({"round": 1}, previous["lead"]["state"])
        self.assertNotIn("group", previous)
        self.store.save_checkpoints("joint", [
            ("lead", {"round": 2}, "in_progress"), ("group", {"done": True}, "completed"),
        ], attempt=2)
        restored = self.open_store().load_checkpoints("joint")
        self.assertEqual({"lead", "group"}, set(restored))
        self.assertEqual({"done": True}, restored["group"]["state"])
        self.assertEqual("in_progress", restored["lead"]["status"])
        self.assertEqual([2, 2], [row["attempt"] for row in restored.values()])

    def test_installation_binding_survives_concurrent_operators_without_reassignment(self):
        peer = self.open_store()
        ready = Barrier(2)

        def bind(store, tenant):
            ready.wait(timeout=10)
            try:
                store.save_installation(708, "org", tenant, actor="operator")
                return tenant
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [pool.submit(bind, owner, team) for owner, team in
                         ((self.store, TENANT), (peer, "other"))]
            winner, = [result for job in responses if (result := job.result())]
        self.assertEqual(self.store.installation_tenant(708), winner)
        peer.save_installation(708, "ORG", winner, actor="operator")
        with self.assertRaisesRegex(ValueError, "already bound"):
            peer.save_installation(708, "another", winner, actor="operator")
        log, = self.store.list_audit(winner)
        self.assertEqual((log["actor"], log["resource"]), ("operator", "708"))

    def test_operator_membership_and_repository_updates_are_atomic_with_audit(self):
        from evoagent.auth import AuthManager, hash_password

        db = self.store
        db.enroll_member(TENANT, "alice", "developer", actor="admin", password_hash=hash_password("sample-pass-one"))
        auth = AuthManager(db, "demo")
        session = "Bearer " + auth.login("alice", "sample-pass-one")["access_token"]
        self.assertTrue(auth.authenticate(session).can("review"))
        with self.assertRaisesRegex(ValueError, "exists"):
            db.enroll_member("two", "alice", "admin", actor="admin", password_hash="other")
        with self.assertRaisesRegex(ValueError, "unknown"):
            db.enroll_member("two", "typo", "admin", actor="admin")
        db.enroll_member("two", "alice", "maintainer", actor="admin")
        db.enroll_member(TENANT, "alice", "auditor", actor="admin")
        with self.assertRaises(PermissionError):
            auth.authenticate(session)
        restarted = AuthManager(self.open_store(), "demo", bootstrap_username="alice",
                                bootstrap_password="different-demo", default_tenant_id=TENANT)
        self.assertEqual(restarted.login("alice", "sample-pass-one", TENANT)["role"], "auditor")
        self.assertEqual(restarted.login("alice", "sample-pass-one", "two")["role"], "maintainer")

        with patch.object(db, "write_audit", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                db.grant_repository(TENANT, "Team/Repo", True, actor="admin")
        self.assertFalse(db.repository_allowed(TENANT, REPOSITORY, True))
        db.grant_repository(TENANT, "Team/Repo", True, actor="admin")
        self.assertTrue(db.repository_allowed(TENANT, REPOSITORY, True))
        self.assertFalse(db.repository_allowed(TENANT, "team/another"))
        db.grant_repository(TENANT, REPOSITORY, False, actor="admin")
        self.assertFalse(db.repository_allowed(TENANT, "TEAM/REPO", True))
        self.assertEqual(len(db.list_audit(TENANT)), 4)
        self.assertNotIn("pbkdf2", str(db.list_audit(TENANT)))

    def test_approved_repair_is_immutable_across_restarts_and_honors_expiry(self):
        import time
        from evoagent.review.policy import Policies
        self.assertFalse(self.store.repository_allowed(TENANT, REPOSITORY, True))
        self.store.grant_repository(TENANT, REPOSITORY, True)
        self.store.create("source", REPOSITORY, 15, {"head_sha": REVISION[1]}, TENANT, diff="original")
        self.store.succeed("source", ReviewReport(REPOSITORY, 15, "Ready", "high"),
                           TraceEvent(3, TaskState.SUCCESS, "Saved", utc_now()))
        proposal = self.store.repairs.save(TENANT, "owner", "source", REVISION[1], "finding",
                                           "policy", "trusted patch")
        peer = self.open_store().repairs
        self.assertEqual(peer.get(TENANT, proposal["id"]), proposal)
        authorized = peer.finish(TENANT, "ops", proposal, "ok", {"passed": True})
        repeated = self.store.repairs.finish(TENANT, "ops", proposal, "ok", {"passed": False})
        self.assertEqual(authorized, repeated)
        self.assertEqual(authorized["state"], "verified")
        self.assertEqual([e["action"] for e in self.store.list_audit(TENANT)],
                         ["repair.verified", "repair.preview", "repository.grant"])
        self.store.governance.run(TENANT, "ops", Policies({"defaults": {"retention_days": 1}}),
                                  now=time.time()+1e6, apply=True)
        with self.assertRaises(ValueError):
            peer.get(TENANT, proposal["id"])
        with self.assertRaises(ValueError):
            peer.finish(TENANT, "ops", proposal, "ok", {"passed": True})
        with self.store.repairs.connect() as conn:
            self.assertFalse(conn.execute("SELECT patch FROM review_repairs").fetchone()["patch"])

    def test_retention_preserves_pending_publication_and_scrubs_expired_payload(self):
        import time
        from evoagent.review.policy import Policies
        policies = Policies({"defaults": {"retention_days": 1}})
        for task_id in ("safe", "pending"):
            self.store.create(task_id, REPOSITORY, 1, {}, TENANT, diff="private diff")
            self.store.succeed(task_id, ReviewReport(REPOSITORY, 1, "Ready", "low"),
                TraceEvent(3, TaskState.SUCCESS, "Saved", utc_now()),
                publication={"installation_id": 5} if task_id == "pending" else None)
        result = self.open_store().governance.run(TENANT, "ops", policies, now=time.time()+1e6, apply=True)
        self.assertEqual(result["expired"], 1)
        self.assertEqual(self.store.get_task_payload("pending"), "private diff")
        self.assertFalse(self.store.get_task_payload("safe"))
        self.assertTrue(self.store.get("safe")["input"]["expired"])
        self.assertEqual(self.store.list_audit(TENANT)[0]["action"], "retention.apply")

    def test_release_samples_can_promote_once_and_explicitly_roll_back(self):
        from evoagent.rollout import ReleaseManager
        manager = ReleaseManager(self.store)
        config = {"stable_version": 1, "candidate_version": 2, "stable": {"profile": "local"},
                  "candidate": {"profile": "evidence"}, "auto_promote": True, "shadow_percent": 100,
                  "min_samples": 2}
        deployment = manager.configure(TENANT, "llm-review", config)
        other = self.open_store()
        for task_id in ("a", "a", "b"):
            manager.observe_shadow(TENANT, "llm-review", task_id, "shadow", {"finding_keys": []},
                                   {"finding_keys": []})
        self.assertEqual(other.get_deployment(TENANT, "llm-review")["status"], "promoted")
        self.assertEqual(other.get_deployment(TENANT, "llm-review")["samples"], 2)
        self.assertEqual(len(other.list_release_observations(TENANT, "llm-review")), 2)
        prior = other.release_store.rollback(TENANT, "llm-review", deployment["generation"])
        self.assertEqual(prior["stable"], config["stable"])

    def test_inline_request_replay_and_takeover_keep_one_fenced_owner(self):
        from evoagent.dispatch import INLINE_GENERATION, ObsoleteExecution

        db = self.store
        payload = {"mode": "local", "requested_by": "owner", "request_digest": "abc"}
        with (patch.object(db, "write_audit", side_effect=RuntimeError("audit unavailable")),
              self.assertRaisesRegex(RuntimeError, "audit unavailable")):
            db.create("inline", REPOSITORY, 1, payload, TENANT, diff="change", inline_seconds=30)
        peer = self.open_store()
        self.assertIsNone(peer.get("inline"))
        self.assertIsNone(peer.dispatch.get("inline"))
        self.assertIsNone(peer.get_task_payload("inline"))

        self.assertTrue(db.create("inline", REPOSITORY, 1, payload, TENANT, diff="change", inline_seconds=30))
        self.assertFalse(peer.create("inline", REPOSITORY, 1, payload, TENANT, diff="retry", queued=True))
        self.assertEqual(peer.get_task_payload("inline"), "change")
        self.assertEqual(len(peer.list_audit(TENANT)), 1)
        owner = db.dispatch.get("inline")
        self.assertEqual((owner["generation"], owner["status"]), (INLINE_GENERATION, "running"))
        self.assertIsNone(peer.dispatch.reserve(30, now=owner["due"] - 1))
        next_job = peer.dispatch.reserve(30, now=owner["due"])
        worker = peer.dispatch.acquire("inline", TENANT, 30, now=owner["due"] + 1,
                                       generation=next_job["generation"])
        with db.dispatch.executing(owner):
            self.assertFalse(db.dispatch.renew(owner, 60))
            with self.assertRaises(ObsoleteExecution):
                db.fail("inline", "stale", TraceEvent(1, TaskState.FAILED, "stale", utc_now()))
        with peer.dispatch.executing(worker):
            peer.succeed("inline", ReviewReport(REPOSITORY, 1, "verified", "low"),
                         TraceEvent(1, TaskState.SUCCESS, "done", utc_now()))
        self.assertEqual(db.dispatch.get("inline")["status"], "done")
        self.assertEqual([e["state"] for e in db.get("inline")["trace"]], ["SUCCESS"])

    def test_dispatch_and_review_input_roll_back_on_creation_audit_error(self):
        payload = {"mode": "local", "requested_by": "owner"}
        with (patch.object(self.store, "write_audit", side_effect=RuntimeError("audit down")),
              self.assertRaisesRegex(RuntimeError, "audit down")):
            self.store.create("unrecorded", REPOSITORY, 1, payload, TENANT, diff="fixture", queued=True)
        other = self.open_store()
        self.assertIsNone(other.get("unrecorded", TENANT))
        self.assertIsNone(other.get_task_payload("unrecorded"))
        self.assertIsNone(other.dispatch.get("unrecorded"))
        other.create("unrecorded", REPOSITORY, 1, payload, TENANT, diff="fixture", queued=True)
        event, = self.store.list_audit(TENANT)
        self.assertEqual(event["actor"], "owner")
        self.assertTrue(event["detail"]["async"])
        self.assertEqual(event["detail"]["mode"], "local")

    def test_unaudited_deployment_or_rollback_cannot_commit(self):
        from evoagent.rollout import ReleaseManager

        admin = ReleaseManager(self.store)
        db = self.store.release_store
        spec = {"candidate_version": 2, "candidate": {"profile": "local"}}
        with patch.object(db, "write_audit", side_effect=RuntimeError("audit down")):
            with self.assertRaisesRegex(RuntimeError, "audit down"):
                admin.configure(TENANT, "llm-review", spec, actor="owner")
        self.assertIsNone(db.get(TENANT, "llm-review"))
        running = admin.configure(TENANT, "llm-review", spec, actor="owner")
        with patch.object(db, "write_audit", side_effect=RuntimeError("audit down")):
            with self.assertRaisesRegex(RuntimeError, "audit down"):
                db.rollback(TENANT, "llm-review", running["generation"], actor="owner")
        self.assertEqual(self.open_store().release_store.get(TENANT, "llm-review"), running)

    def test_github_check_outbox_is_transactional_and_visible_after_restart(self):
        self.store.create("task", REPOSITORY, 1, {}, TENANT)
        self.store.succeed("task", ReviewReport(REPOSITORY, 1, "Ready", "low"),
                           TraceEvent(3, TaskState.SUCCESS, "Saved", utc_now()),
                           publication={"installation_id": 5, "check_head": "a"*40})
        queue = self.open_store().updates
        self.assertFalse(queue.for_task("task", "another"))
        first = queue.claim(10, 5)
        self.assertIsNone(self.store.updates.claim(11, 5))
        self.assertTrue(queue.sending(first, "task", "a"*40, 12))
        second = queue.claim(18, 5)
        self.assertEqual(second["status"], "sending")
        self.store.updates.finish(first, "failed")
        self.assertEqual(queue.for_task("task", TENANT)[0]["status"], "sending")
        queue.finish(second, "published")
        self.assertEqual(queue.for_task("task", TENANT)[0]["status"], "published")

    def test_review_cases_and_curated_feedback_share_the_transactional_store(self):
        from test_inbox import undecided
        report = undecided(self.store, "review", TENANT)
        case_id, = report.execution["case_ids"]
        peer = self.open_store()
        result = peer.inbox.act(TENANT, case_id, "operator", "accept", "verified", "a"*40)
        self.assertEqual(result["state"], "accepted")
        label = peer.inbox.submit(peer.get("review"), "missed_issue", {"path": "a.py", "line": 1},
                                  "missed assertion", "user")
        self.assertFalse(self.store.list_failure_cases(True, 10, TENANT))
        self.assertEqual(self.store.inbox.labels(TENANT)[0]["detail"]["note"], "missed assertion")
        self.assertEqual(self.store.inbox.adjudicate(TENANT, label["id"], "maintainer", True,
                                                    "verified")["state"], "approved")

    def test_incremental_anchor_needs_reusable_coverage_and_the_same_release(self):
        options = {"policy_version": "a", "release": {"profile": "local", "generation": 4}}
        def review(name, head, coverage):
            self.store.create(name, REPOSITORY, 1, options, TENANT, revision=(REVISION[0], head))
            self.store.succeed(name, ReviewReport(REPOSITORY, 1, "ok", "low",
                               execution={"coverage": {"status": coverage}}),
                               TraceEvent(1, TaskState.SUCCESS, "done", utc_now()))

        review("partial", REVISION[1], "partial")
        previous = self.open_store().review_revisions.previous_head
        args = (TENANT, REPOSITORY, 1, (REVISION[0], "e" * 40))
        self.assertIsNone(previous(*args, options))
        review("complete", "c" * 40, "complete")
        self.assertEqual(previous(*args, options), "c" * 40)
        self.assertIsNone(previous(*args, dict(options, release={"generation": 5})))
        self.assertIsNone(previous(*args, dict(options, policy_version="b")))

    def test_dashboard_isolates_open_jobs_and_unresolved_cases_by_tenant(self):
        db = self.store
        for name in ("ready", "sending", "sent", "running", "dead", "foreign"):
            team = "other" if name == "foreign" else TENANT
            db.create(name, REPOSITORY, 7, {}, team, queued=True)
            if name in ("ready", "foreign"):
                continue
            lease = db.dispatch.reserve(20, task_id=name)
            if name == "sending":
                continue
            db.dispatch.sent(lease, 20)
            if name == "running":
                self.assertTrue(db.dispatch.acquire(name, TENANT, 20))
            elif name == "dead":
                db.dispatch.dead(name, lease["generation"], TENANT)
        for name in ("ready", "foreign", "sent"):
            db.record_failure_case(name, "test", {})
        db.resolve_failure_cases([db.list_task_failure_cases("sent", TENANT)[0]["id"]])
        stats = db.dispatch.stats(TENANT, 300)
        self.assertEqual((stats["queued"], stats["running"]), (3, 1))
        self.assertEqual(db.dispatch.stats("other", 300)["queued"], 1)
        self.assertEqual(db.dashboard_stats(TENANT)["unresolved_failure_cases"], 1)
        self.assertEqual(db.dashboard_stats("other")["unresolved_failure_cases"], 1)
        self.assertEqual(db.dashboard_stats()["unresolved_failure_cases"], 2)

    def test_legacy_terminal_deliveries_without_a_timestamp_are_not_pending(self):
        db = self.store
        db.create("legacy", REPOSITORY, 7, {}, TENANT)
        db.succeed("legacy", ReviewReport(REPOSITORY, 7, "ok", "low"),
                   TraceEvent(1, TaskState.SUCCESS, "sent", utc_now()),
                   publication={"installation_id": None, "check_head": "a" * 40})
        with db.dispatch.connect() as conn:
            conn.execute("UPDATE publication_outbox SET status='PUBLISHED',finished=NULL WHERE task_id='legacy'")
            conn.execute("UPDATE github_updates SET status='failed',finished=NULL WHERE task_id='legacy'")
        window = db.dispatch.stats(TENANT, 300)
        for key in ("pending_publications", "pending_github_updates", "published_window", "failed_publications_window"):
            self.assertEqual(window[key], 0, key)

    def test_delivery_window_tracks_failure_age_and_active_waits_across_backends(self):
        import time
        self.store.create("run", REPOSITORY, 1, {}, TENANT)
        self.store.succeed("run", ReviewReport(REPOSITORY, 1, "none", "low"),
                           TraceEvent(2, TaskState.SUCCESS, "sent", utc_now()),
                           publication={"installation_id": None, "check_head": "c"*40})
        peer = self.open_store()
        lease = self.store.publications.claim(time.time(), 60)
        self.assertEqual(peer.dispatch.stats(TENANT, 300)["pending_publications"], 1)
        self.assertEqual(peer.dispatch.stats(TENANT, 300)["pending_github_updates"], 1)
        self.store.publications.finish(lease, "FAILED", error="offline")
        current = peer.dispatch.stats(TENANT, 300)
        self.assertEqual(current["failed_publications_window"], 1)
        self.assertEqual(peer.dispatch.stats("other", 300)["failed_publications_window"], 0)
        with patch("time.time", return_value=time.time() + 301):
            later = peer.dispatch.stats(TENANT, 300)
        self.assertEqual(later["failed_publications_window"], 0)
        self.assertGreaterEqual(later["oldest_publication_seconds"], 300)
        self.assertEqual(later["pending_github_updates"], 1)

    def test_scoped_rate_and_capacity_are_checked_in_the_same_lease_transaction(self):
        for task, repo in (("a", "org/A"), ("b", "org/a"), ("c", "org/b")):
            self.store.create(task, repo, None, {"capacity": {"repository_reviews_per_minute": 1,
                                                              "repository_concurrency": 1}}, TENANT, queued=True)
        delivery = self.store.dispatch
        self.assertTrue(delivery.reserve(5, scoped=True, now=10**10, task_id="a"))
        self.assertIsNone(delivery.reserve(5, scoped=True, now=10**10+10, task_id="b"))
        self.assertTrue(delivery.reserve(5, scoped=True, now=10**10+10, task_id="c"))
        self.assertTrue(delivery.reserve(5, scoped=True, now=10**10+70, task_id="b"))

    def test_cancel_wins_over_late_completion_and_usage_remains_visible(self):
        from evoagent.runtime import RuntimeCancelled
        self.store.create("cancel", REPOSITORY, 2, {}, TENANT)
        self.store.request_cancel("cancel", TENANT)
        with self.assertRaises(RuntimeCancelled):
            self.store.succeed("cancel", ReviewReport(REPOSITORY, 2, "none", "low"),
                               TraceEvent(2, TaskState.SUCCESS, "done", utc_now()),
                               publication={"installation_id": None})
        self.assertIsNone(self.store.get("cancel")["report"])
        self.assertEqual(self.store.dispatch.stats(TENANT, 60)["pending_publications"], 0)
        self.store.create("normal", REPOSITORY, 3, {}, TENANT)
        self.store.succeed("normal", ReviewReport(REPOSITORY, 3, "none", "low",
                           execution={"coverage": {"status": "partial"}}),
                           TraceEvent(2, TaskState.SUCCESS, "done", utc_now()))
        self.assertFalse(self.store.request_cancel("normal", TENANT))
        self.assertEqual(self.store.usage.window(TENANT, 0)["degraded"], 1)

    def test_cost_reservation_survives_restart_and_is_scoped_per_tenant_and_repository(self):
        from evoagent.runtime import RuntimeBudgetExceeded
        for name, tenant, repo in (("a", TENANT, "t/One"), ("b", TENANT, "t/one"),
                                   ("c", TENANT, "t/two"), ("d", "other", "t/One")):
            self.store.create(name, repo, None, {}, tenant)
        rules = {"tenant_cost_per_day": 0.03, "repository_cost_per_day": 0.02}
        self.store.usage.reserve("a", TENANT, "direct", 1, 300, 20_000_000, rules)
        other = self.open_store()
        with self.assertRaisesRegex(RuntimeBudgetExceeded, "repository-cost"):
            other.usage.reserve("b", TENANT, "direct", 1, 300, 1, rules)
        other.usage.reserve("c", TENANT, "direct", 1, 300, 10_000_000, rules)
        with self.assertRaisesRegex(RuntimeBudgetExceeded, "tenant-cost"):
            other.usage.reserve("a", TENANT, "direct", 2, 300, 1, rules)
        other.usage.reserve("d", "other", "direct", 1, 300, 20_000_000, rules)
        self.assertEqual(self.store.usage.summary("a", TENANT)["unknown"], 1)

    def test_concurrent_database_connections_share_last_budget_slot(self):
        from evoagent.runtime import RuntimeBudgetExceeded
        self.store.create("shared", REPOSITORY, None, {}, TENANT)
        peer = self.open_store()
        gate = Barrier(2)

        def request(store):
            gate.wait(10)
            try:
                store.usage.reserve("shared", TENANT, "direct", 1, 100, None, {"max_calls": 1})
                return True
            except RuntimeBudgetExceeded:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(request, [self.store, peer])), 1)

    def test_delivery_and_revision_are_bound_in_one_database_transaction(self):
        kwargs = dict(revision=REVISION, delivery=("event", "digest"), queued=True)
        with patch.object(self.store.dispatch, "register", side_effect=RuntimeError("not committed")):
            with self.assertRaises(RuntimeError):
                self.store.create("original", REPOSITORY, 12, {}, TENANT, **kwargs)
        self.assertIsNone(self.store.get_webhook("event"))
        self.assertTrue(self.store.create("original", REPOSITORY, 12, {}, TENANT, **kwargs))
        peer = self.open_store()
        self.assertFalse(peer.create("other", REPOSITORY, 12, {}, TENANT, **kwargs))
        with self.assertRaisesRegex(ValueError, "different payload or tenant"):
            peer.create("other", REPOSITORY, 12, {}, "another", **kwargs)
        self.assertIsNone(peer.get("other"))
        self.assertEqual(peer.get_webhook("event")["task_id"], "original")
        self.assertFalse(peer.create("original", REPOSITORY, 12, {}, TENANT, **dict(
            kwargs, delivery=("second", "new-digest"))))
        self.assertEqual(peer.get_webhook("second")["task_id"], "original")

    def test_queue_intent_is_atomic_and_sync_tasks_are_not_reconciled(self):
        delivery = self.store.dispatch
        self.store.create("sync", REPOSITORY, 42, {}, TENANT)
        with patch.object(delivery, "register", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.store.create("lost", REPOSITORY, 42, {}, TENANT, queued=True, diff="delta")
        self.assertIsNone(self.store.get("lost"))
        self.assertIsNone(self.store.get_task_payload("lost"))
        self.store.create("async", REPOSITORY, 42, {}, TENANT, queued=True, diff="delta")
        restarted = self.open_store()
        self.assertIsNone(restarted.dispatch.get("sync"))
        self.assertEqual(restarted.dispatch.get("async")["status"], "ready")
        leased = restarted.dispatch.reserve(10, now=10**10)
        self.assertEqual(leased["task_id"], "async")
        self.assertIsNone(delivery.reserve(10, now=10**10 + 5))
        retry = delivery.reserve(10, now=10**10 + 11)
        self.assertGreater(retry["generation"], leased["generation"])
        self.assertFalse(delivery.sent(leased, 10))
        self.assertTrue(delivery.sent(retry, 10))

    def test_queued_cancellation_is_an_atomic_terminal_transition(self):
        from evoagent.dispatch import ObsoleteExecution
        self.store.create("queued", REPOSITORY, 1, {}, TENANT, queued=True)
        job = self.store.dispatch.acquire("queued", TENANT, 10)
        peer = self.open_store()
        with self.store.dispatch.executing(job):
            self.store.transition("queued", TraceEvent(4, TaskState.EXECUTING, "running", utc_now()))
            self.assertFalse(peer.request_cancel("queued", "wrong"))
            self.assertTrue(peer.request_cancel("queued", TENANT))
            self.assertFalse(self.store.dispatch.renew(job, 10))
            with self.assertRaises(ObsoleteExecution):
                self.store.save_checkpoint("queued", "execution", {"late": True})
            with self.assertRaises(ObsoleteExecution):
                self.store.succeed("queued", ReviewReport(REPOSITORY, 1, "late", "low"),
                                   TraceEvent(5, TaskState.SUCCESS, "done", utc_now()),
                                   publication={"installation_id": 3})
        task = peer.get("queued", TENANT)
        self.assertEqual(task["state"], "CANCELLED")
        self.assertEqual([(e["step"], e["state"]) for e in task["trace"]][-1], (5, "CANCELLED"))
        self.assertEqual(peer.dispatch.get("queued")["status"], "done")
        self.assertIsNone(peer.publications.get("queued"))
        self.assertFalse(peer.request_cancel("queued", TENANT))

    def test_dead_letter_and_task_fail_or_commit_together_once(self):
        db = self.store
        db.create("job", REPOSITORY, 2, {}, TENANT, queued=True)
        peer = self.open_store()
        job = db.dispatch.reserve(30)
        self.assertTrue(db.dispatch.sent(job, 30))
        sql = db.dispatch._sql

        def interrupt(conn, query, args=()):
            if "INSERT INTO trace_events" in query:
                raise OSError("trace write interrupted")
            return sql(conn, query, args)

        with patch.object(db.dispatch, "_sql", side_effect=interrupt), self.assertRaises(OSError):
            db.dispatch.dead("job", job["generation"], TENANT)
        self.assertEqual(peer.dispatch.get("job")["status"], "sent")
        self.assertEqual(peer.get("job")["state"], "PENDING")
        ready = Barrier(2)

        def finish(store):
            ready.wait(timeout=10)
            return store.dispatch.dead("job", job["generation"], TENANT)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(finish, [db, peer])), 1)
        self.assertEqual(peer.dispatch.get("job")["status"], "dead")
        self.assertEqual(peer.get("job")["state"], "FAILED")
        self.assertEqual([e["state"] for e in peer.get("job")["trace"]], ["FAILED"])
        self.assertEqual(len(db.list_alerts(TENANT)), 1)

    def test_expired_notification_must_reenter_admission_control(self):
        self.store.create("first", REPOSITORY, 2, {}, TENANT, queued=True)
        self.store.create("second", REPOSITORY, 3, {}, TENANT, queued=True)
        d = self.store.dispatch
        start = 10**10
        self.assertTrue(d.reserve(5, task_id="first", tenant_limit=1, now=start))
        self.assertTrue(d.reserve(5, task_id="second", tenant_limit=1, now=start+6))
        self.assertIsNone(d.acquire("first", TENANT, 5, require_reservation=True, now=start+7))
        self.assertTrue(d.acquire("second", TENANT, 5, require_reservation=True, now=start+7))

    def test_displaced_worker_cannot_store_a_checkpoint_result_or_publication(self):
        from evoagent.dispatch import ObsoleteExecution
        self.store.create("task", REPOSITORY, 42, {}, TENANT, queued=True)
        later = self.open_store()
        first = self.store.dispatch.acquire("task", TENANT, 10, now=100)
        self.assertIsNone(later.dispatch.acquire("task", TENANT, 10, now=101))
        self.assertIsNone(later.dispatch.acquire("task", "wrong", 10, now=112))
        event = TraceEvent(1, TaskState.SUCCESS, "saved", utc_now())
        with self.store.dispatch.executing(first):
            self.store.save_checkpoint("task", "step", {"owner": 1})
            second = later.dispatch.acquire("task", TENANT, 10, now=112)
            self.assertGreater(second["generation"], first["generation"])
            self.assertFalse(self.store.dispatch.renew(first, 10))
            for write in (
                lambda: self.store.save_checkpoint("task", "step", {"owner": 0}),
                lambda: self.store.save_checkpoints("task", [
                    ("step", {"owner": 0}, "in_progress"), ("new-group", {}, "completed"),
                ]),
                lambda: self.store.save_task_payload("task", "wrong"),
                lambda: self.store.transition("task", event),
                lambda: self.store.fail("task", "late", event),
                lambda: self.store.cancel("task", event),
                lambda: self.store.succeed("task", ReviewReport(REPOSITORY, 42, "late", "low"),
                                           event, publication={"installation_id": 7}),
            ):
                with self.assertRaises(ObsoleteExecution):
                    write()
        self.assertEqual(later.load_checkpoints("task")["step"]["state"]["owner"], 1)
        self.assertNotIn("new-group", later.load_checkpoints("task"))
        self.assertIsNone(later.publications.get("task"))
        with later.dispatch.executing(second):
            later.succeed("task", ReviewReport(REPOSITORY, 42, "current", "low"), event)
        self.assertEqual(self.store.get("task")["report"]["summary"], "current")
        self.assertEqual(self.store.dispatch.get("task")["status"], "done")
        self.assertIsNone(later.dispatch.acquire("task", TENANT, 10, now=10**10))

    def test_dispatch_turns_and_capacity_are_shared_across_processes(self):
        for task, tenant, repo in [("a", "one", "x"), ("b", "one", "x"),
                                   ("c", "one", "y"), ("d", "two", "x")]:
            self.store.create(task, repo, 1, {}, tenant, queued=True)
        other = self.open_store()
        limits = dict(tenant_limit=2, repository_limit=1, per_minute=2)
        now = 10**10
        first = self.store.dispatch.reserve(150, now=now, **limits)
        self.assertEqual(first["task_id"], "a")
        self.assertEqual(other.dispatch.reserve(150, now=now+1, **limits)["task_id"], "d")
        self.assertEqual(other.dispatch.reserve(150, now=now+2, **limits)["task_id"], "c")
        self.assertIsNone(other.dispatch.reserve(150, now=now+3, **limits))
        lease = self.store.dispatch.acquire("a", "one", 200, now=now+4)
        with self.store.dispatch.executing(lease):
            self.store.succeed("a", ReviewReport("x", 1, "ok", "low"),
                               TraceEvent(1, TaskState.SUCCESS, "ok", utc_now()))
        self.assertIsNone(other.dispatch.reserve(150, now=now+5, **limits))
        self.assertEqual(other.dispatch.reserve(150, now=now+65, **limits)["task_id"], "b")

    def test_two_consumers_racing_one_task_have_only_one_writer(self):
        self.store.create("task", REPOSITORY, 17, {}, TENANT, queued=True)
        start = Barrier(2, timeout=5)
        def acquire(store):
            start.wait()
            return store.dispatch.acquire("task", TENANT, 20)
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(acquire, [self.open_store(), self.open_store()]))
        self.assertEqual(sum(bool(x) for x in result), 1)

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
