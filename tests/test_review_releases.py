from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_direct_review import Responses, service_for, CHANGE


CONFIG = {
    "stable_version": 1, "candidate_version": 2, "stable": {"profile": "local"},
    "candidate": {"profile": "evidence"}, "shadow_percent": 100, "min_samples": 1,
    "max_error_rate": 0.1, "max_disagreement_rate": 0, "auto_promote": True,
}


class ReviewReleaseTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = Responses(*([{"findings": []}] * 10))
        self.service = service_for(self, root, self.client)
        self.store = self.service.store
        self.releases = self.service.releases

    def configure(self, **extra):
        return self.releases.configure("default", "llm-review", {**CONFIG, **extra})

    def review(self, number=7):
        return self.service.create_review("org/app", CHANGE, number)

    def run_shadow(self, primary):
        self.assertEqual(primary["report"]["reviewer"], "local-rules")
        task = self.store.get(primary["task_id"])
        child_id = task["input"]["shadow_task_id"]
        self.assertEqual(self.store.dispatch.get(child_id)["status"], "ready")
        self.service._process_queued({"task_id": child_id, "tenant_id": "default"})
        return self.store.get(child_id)

    def test_invalid_release_input_preserves_the_current_generation(self):
        previous = self.configure()
        for extra in ({"canary_percent": 80, "shadow_percent": 80}, {"shadow_percent": None},
                      {"canary_percent": 0.3}, {"shadow_percent": True}, {"canary_percent": "5"},
                      {"candidate": {"model": "  "}}, {"candidate": {"profile": "local", "model": "x"}}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.configure(candidate_version=3, **extra)
        with self.assertRaisesRegex(ValueError, "stable_version"):
            self.releases.configure("default", "llm-review", {"candidate_version": 3, "stable": CONFIG["stable"]})
        self.assertEqual(self.store.get_deployment("default", "llm-review"), previous)

    def test_incomplete_or_different_primary_is_kept_out_of_promotion_samples(self):
        self.configure()
        fetch = self.store.get
        for index, issue in enumerate(("partial", "different")):
            primary = self.review(17 + index)
            damaged = fetch(primary["task_id"])
            execution = damaged["report"]["execution"]
            if issue == "partial":
                execution["coverage"]["status"] = "partial"
            else:
                execution["revision"]["diff_sha256"] = "0"*64

            def read(task_id, tenant_id=None):
                return damaged if task_id == primary["task_id"] else fetch(task_id, tenant_id)

            with patch.object(self.store, "get", side_effect=read):
                self.run_shadow(primary)
            state = self.store.get_deployment("default", "llm-review")
            self.assertEqual((state["status"], state["shadow_samples"], state["samples"]), ("running", 0, 0))
        observations = self.store.list_release_observations("default", "llm-review")
        self.assertEqual(len(observations), 2)
        self.assertTrue(all(row["primary"]["regressions"] for row in observations))
        self.run_shadow(self.review(20))
        self.assertEqual(self.store.get_deployment("default", "llm-review")["status"], "promoted")

    def test_shadow_is_atomic_and_cannot_touch_publication_or_human_cases(self):
        self.configure()
        primary = self.review()
        shadow = self.run_shadow(primary)
        self.assertEqual(shadow["report"]["execution"]["profile"], "evidence")
        self.assertEqual(shadow["input"]["shadow_of"], primary["task_id"])
        self.assertIsNone(self.store.publications.get(shadow["id"]))
        self.assertFalse(self.store.inbox.list_cases("default", shadow["id"]))
        self.assertEqual(self.store.get_deployment("default", "llm-review")["status"], "promoted")
        later = self.review(8)
        self.assertEqual(later["report"]["execution"]["release"]["version"], 2)
        self.assertEqual(later["report"]["execution"]["profile"], "evidence")
        self.assertEqual(len(self.client.calls), 2)

    def test_canary_quality_regression_rolls_back_and_stays_tenant_local(self):
        self.configure(candidate={"profile": "evidence", "max_calls": 0},
                       canary_percent=100, shadow_percent=0)
        trial = self.review()
        self.assertIn("call-budget", trial["report"]["execution"]["coverage"]["reasons"])
        self.assertEqual(self.store.get_deployment("default", "llm-review")["status"], "rolled_back")
        rerouted = self.review()
        self.assertEqual(rerouted["report"]["execution"]["release"]["version"], 1)
        self.assertEqual(rerouted["report"]["reviewer"], "local-rules")
        self.assertFalse(self.client.calls)
        self.assertIsNone(self.store.get_deployment("other", "llm-review"))

    def test_unknown_cost_blocks_cost_limited_promotion(self):
        self.configure(max_candidate_cost_usd=0.02)
        primary = self.review()
        self.run_shadow(primary)
        self.assertEqual(self.store.get_deployment("default", "llm-review")["status"], "rolled_back")
        observation, = self.store.list_release_observations("default", "llm-review")
        self.assertIn("unpriced", observation["candidate"]["regressions"])

    def test_old_observation_cannot_promote_a_new_deployment(self):
        self.configure()
        first = self.review()
        self.configure(candidate_version=3)
        self.run_shadow(first)
        deployment = self.store.get_deployment("default", "llm-review")
        self.assertEqual(deployment["status"], "running")
        self.assertEqual(deployment["shadow_samples"], 0)

    def test_version_redefinition_and_unapproved_model_are_rejected(self):
        self.configure()
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.configure(candidate={"profile": "classic"})
        self.configure(candidate_version=3, canary_percent=100, shadow_percent=0,
                       candidate={"profile": "evidence", "model": "unlisted"})
        with self.assertRaisesRegex(ValueError, "model"):
            self.review()
        self.assertFalse(self.client.calls)

    def test_prepared_shadow_and_primary_roll_back_together(self):
        self.configure()
        with patch.object(self.store.dispatch, "register", side_effect=RuntimeError("db interrupted")):
            with self.assertRaisesRegex(RuntimeError, "db interrupted"):
                self.review()
        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["state"], "FAILED")
        self.assertIsNone(self.store.get(tasks[0]["id"])["report"])

    def test_authorized_variant_uses_selected_client_without_mutating_stable_client(self):
        from evoagent.review.policy import Policies
        self.service.policies = Policies({"defaults":{"models":["fixture","alternate"]}})
        self.configure(candidate={"profile": "evidence", "model": "alternate"},
                       canary_percent=100, shadow_percent=0)
        trial = self.review()
        self.assertEqual(trial["report"]["execution"]["model_call_log"][0]["model"], "alternate")
        self.assertEqual(self.client.model, "fixture")
        self.assertEqual(self.store.get_deployment("default", "llm-review")["samples"], 1)
        self.service._observe_review(self.store.get(trial["task_id"]), failed=False)
        self.assertEqual(self.store.get_deployment("default", "llm-review")["samples"], 1)

    def test_rollback_after_promotion_restores_bound_stable_manifest(self):
        rollout = self.configure()
        self.run_shadow(self.review())
        with self.assertRaisesRegex(ValueError, "generation"):
            self.store.release_store.rollback("default", "llm-review", "stale")
        rollback = self.store.release_store.rollback("default", "llm-review", rollout["generation"])
        self.assertEqual(rollback["stable_version"], 1)
        self.assertEqual(self.review()["report"]["reviewer"], "local-rules")
