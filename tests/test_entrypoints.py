"""Every review entrypoint delegates to the same orchestrator with isolated offline settings."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from diffledger.cli import main
from github_fixtures import trusted_pull
from evoagent.service import ReviewService
from test_incremental_review import BASE, FIRST, FULL
from test_operations import local_settings


class EntrypointTests(unittest.TestCase):
    def test_fresh_service_can_run_an_offline_review_with_the_documented_defaults(self):
        from evoagent.config import Settings

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = Settings.from_env({"EVOAGENT_DB_PATH": str(root / "local.db")})
        with patch("evoagent.service.JsonChatClient", side_effect=AssertionError("network")):
            service = ReviewService(settings)
            self.addCleanup(service.close)
            self.assertTrue(service.readiness()["ready"])
            run = service.create_review("example/repo", FULL)
            self.assertEqual(run["state"], "SUCCESS")
            self.assertEqual(run["report"]["execution"]["profile"], "local")
            self.assertEqual(run["report"]["execution"]["llm_calls"], 0)

    def test_doctor_rejects_unrunnable_roles_missing_models_and_invalid_policy(self):
        for values, reason in [
            ({"EVOAGENT_REVIEW_ENGINE": "agentic"}, "configured model"),
            ({"EVOAGENT_REVIEW_ENGINE": "other"}, "engine"),
            ({"EVOAGENT_REVIEW_PROFILE": "unknown"}, "profile"),
            ({"EVOAGENT_REVIEW_PROFILE": "evidence"}, "configured model"),
            ({"EVOAGENT_PROCESS_ROLE": "worker"}, "Redis"),
            ({"EVOAGENT_PROCESS_ROLE": "publisher"}, "auto_post_review"),
            ({"EVOAGENT_REVIEW_POLICY": "missing-example-policy.json"}, "policy"),
            ({"EVOAGENT_AUTH_REQUIRED": "truthy"}, "EVOAGENT_AUTH_REQUIRED"),
            ({"EVOAGENT_LLM_INPUT_COST_PER_MILLION": "nan"}, "prices"),
            ({"EVOAGENT_LLM_OUTPUT_COST_PER_MILLION": "inf"}, "prices"),
        ]:
            with self.subTest(settings=values):
                errors = io.StringIO()
                self.assertEqual(main(["doctor"], environ=values, stdout=io.StringIO(), stderr=errors), 1)
                self.assertIn(reason, errors.getvalue())

    def test_explicit_local_engine_ignores_remote_config_and_custom_provider_stays_agentic(self):
        from evoagent.config import Settings

        values = {"EVOAGENT_LLM_BASE_URL": "https://example.invalid",
                  "EVOAGENT_LLM_API_KEY": "fixture", "EVOAGENT_LLM_MODEL": "offline-example"}
        self.assertEqual(Settings.from_env(values).review_engine, "agentic")
        values.update(EVOAGENT_REVIEW_ENGINE="local")
        stdout = io.StringIO()
        self.assertEqual(main(["doctor"], environ=values, stdout=stdout), 0)
        self.assertIn("provider: local", stdout.getvalue())
        self.assertNotIn("fixture", stdout.getvalue())

    def test_local_cli_preserves_size_limits_and_ignores_ambient_deployment(self):
        import os
        ambient = {**os.environ, "EVOAGENT_DATABASE_URL": "not-a-live-db", "EVOAGENT_REDIS_URL": "invalid",
                   "EVOAGENT_REVIEW_ENGINE": "agentic", "EVOAGENT_PROCESS_ROLE": "publisher"}
        with patch.object(os, "environ", ambient):
            out = io.StringIO()
            code = main(["review", "--format", "json", "--detailed"],
                        stdin=io.StringIO(FULL + " " * 1048576), stdout=out)
            self.assertEqual(code, 1)
            self.assertIn("maximum size", out.getvalue())
            self.assertEqual(main(["review"], stdin=io.StringIO(FULL), stdout=io.StringIO()), 0)

    def test_cli_detailed_compact_and_webhook_share_the_runtime(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        service = ReviewService(local_settings(root, review_engine="local"))
        self.addCleanup(service.close)
        service.github = Mock()
        ref = trusted_pull("org/repo", 6, BASE, FIRST)
        service.github.get_pull_request.return_value = ref
        service.github.fetch_diff.return_value = FULL
        payload = {"action": "opened", "number": 6, "repository": {"full_name": "org/repo"},
                   "pull_request": {**ref, "diff_url": "https://github.com/org/repo/pull/6.diff"}}
        with patch.object(service.queue, "submit") as delivery:
            result = service.handle_github_pull_request(payload, "ev-1", "digest")
        service._process_queued(delivery.call_args.args[0])
        webhook = service.store.get(result["task_id"])["report"]
        review = service.create_review("org/repo", FULL, 6, base_sha=BASE, head_sha=FIRST)["report"]
        outputs = []
        real = ReviewService.create_review
        with patch.object(ReviewService, "create_review", autospec=True, side_effect=real) as create, \
                patch("evoagent.service.JsonChatClient", side_effect=AssertionError("model call")):
            for flags in [[], ["--detailed"]]:
                out = io.StringIO()
                args = ["review", "--format", "json", "--base-sha", BASE, "--head-sha", FIRST,
                        "--repository", "org/repo", *flags]
                self.assertEqual(main(args, stdin=io.StringIO(FULL), stdout=out), 0)
                outputs.append(json.loads(out.getvalue()))
            self.assertEqual(create.call_count, 2)
            self.assertTrue(all(call.args[0].settings.review_engine == "local"
                                for call in create.call_args_list))
        compact, detail = outputs
        self.assertEqual(compact["findings"], review["findings"])
        for key in ("revision", "coverage", "policy", "profile", "snapshot"):
            self.assertEqual(detail["execution"][key], review["execution"][key], key)
            self.assertEqual(webhook["execution"][key], review["execution"][key], key)
        self.assertEqual(detail["execution"]["llm_calls"], 0)
