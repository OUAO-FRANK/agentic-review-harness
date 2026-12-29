import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from agentic_fake import enable_agentic_service
from diffledger.cli import main
from evoagent.config import Settings
from evoagent.contract_runtime import _BoundedChat
from evoagent.models import Finding, Severity
from evoagent.report import to_markdown
from evoagent.service import ReviewService
from evoagent.runtime import RuntimeBudgetExceeded
from evoagent.telemetry import ExecutionLedger


BASE, HEAD = "a" * 40, "b" * 40
DIFF = "--- a/cart.py\n+++ b/cart.py\n@@ -1 +1 @@\n-old()\n+new()\n"
ENV = {
    "EVOAGENT_LLM_BASE_URL": "https://provider.invalid/api",
    "EVOAGENT_LLM_MODEL": "offline", "EVOAGENT_LLM_API_KEY": "not-a-credential",
    "EVOAGENT_CONTRACT_REVIEW": "true",
}


class ContractRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("os.environ", dict(ENV)))
        self.chat = self.enterContext(patch("evoagent.llm.JsonChatClient.complete_json"))

        def empty(role, system, user, ledger, max_tokens):
            ledger.record_model(role, "fake", "offline", {"prompt_tokens": 10}, 10)
            return {"findings": []}

        self.chat.side_effect = empty

    def service(self, **options):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        settings = replace(Settings.from_env(), db_path=str(Path(folder, "tasks.db")), **options)
        service = ReviewService(settings)
        self.addCleanup(service.close)
        return service

    def cli(self, *args, env=ENV):
        output = io.StringIO()
        code = main(["review", "--format", "json", *args], environ=env, stdin=io.StringIO(DIFF),
                    stdout=output, stderr=io.StringIO())
        return code, json.loads(output.getvalue())

    def test_explicit_cli_flag_only_and_no_silent_fallback_to_rules(self):
        self.cli()
        self.chat.assert_not_called()
        code, response = self.cli("--contracts", env={})
        self.assertEqual((1, "error"), (code, response["status"]))
        self.chat.assert_not_called()
        code, response = self.cli("--contracts")
        self.assertEqual((0, "contract-reviewer"), (code, response["reviewer"]))
        self.assertEqual("patch", response["repository_context"]["mode"])
        self.assertGreater(response["execution"]["llm_calls"], 0)

    def test_budget_failure_must_not_be_reported_as_a_clean_review(self):
        code, response = self.cli("--contracts", env={**ENV, "EVOAGENT_AGENT_TOKEN_BUDGET": "1"})
        self.assertEqual((1, "error"), (code, response["status"]))
        self.chat.assert_not_called()

    def test_estimated_usage_limits_further_calls_under_same_role(self):
        service = self.service(agent_token_budget=1800)
        chat = _BoundedChat(service.settings, service.chat_client, None)
        ledger = ExecutionLedger("test")

        def missing_usage(role, system, user, ledger, max_tokens):
            ledger.record_model(role, "fake", "offline", {}, 2)
            return {"findings": []}

        self.chat.side_effect = missing_usage
        chat.complete_json("review", "prompt", "x" * 5000, ledger, 200)
        with self.assertRaises(RuntimeBudgetExceeded):
            chat.complete_json("review", "prompt", "y" * 5000, ledger, 200)
        self.assertEqual(1, self.chat.call_count)
        self.assertEqual(1, ledger.summary()["estimated_model_calls"])

    def test_model_retry_keeps_draft_and_all_attempts_across_restart(self):
        service = self.service(llm_input_cost_per_million=2, llm_output_cost_per_million=3)
        service.harness.runtime.node_retries = 0
        service.queue.submit = Mock()
        task_id = service.enqueue_review("org/repo", DIFF)["task_id"]
        scheduled = service.queue.submit.call_args.args[0]
        calls = []

        def reply(role, system, user, ledger, max_tokens):
            calls.append(role)
            ok = len(calls) != 2
            ledger.record_model(role, "fake", "offline", {"prompt_tokens": 10, "completion_tokens": 5},
                                20, ok)
            if not ok:
                raise RuntimeError("temporarily unavailable")
            if role == "behavior-reviewer":
                return {"findings": [{"anchor": "A1", "title": "Missing cart", "trigger": "Empty cart",
                                      "effect": "Charges one", "test": "Assert zero cost"}]}
            return {"decisions": []}

        self.chat.side_effect = reply
        with self.assertRaises(RuntimeError):
            service._process_queued(scheduled)
        restarted = ReviewService(service.settings)
        self.addCleanup(restarted.close)
        restarted._process_queued(scheduled)
        self.assertEqual(["behavior-reviewer", "contract-challenge", "contract-challenge"], calls)
        execution = restarted.store.get(task_id)["report"]["execution"]
        self.assertEqual((3, 1), (execution["llm_calls"], execution["failed_model_calls"]))
        self.assertEqual(45, execution["total_tokens"])
        self.assertAlmostEqual(0.000105, execution["cost_usd"])
        self.assertEqual(1, execution["restored_model_calls"])

    def test_api_publishes_only_the_confirmed_candidate(self):
        service = self.service()
        diff = "--- a/cart.py\n+++ b/cart.py\n@@ -1 +1,2 @@\n-return 0\n+total = 0\n+return total + 1\n"
        draft = {"anchor": "A2", "title": "Empty cart costs one", "trigger": "Empty cart",
                 "effect": "Charges one", "test": "Assert zero cost", "fix": "Return total"}
        self.chat.side_effect = [
            {"findings": [draft, dict(draft, title="Unclear case", trigger="Unknown state")]},
            {"decisions": [
                {"index": 0, "source": "A1", "verdict": "supported", "reason": "Missing guard",
                 "quote": "total = 0", "introduced": True, "reachable": True, "violated": True,
                 "outcome": "Returns one instead of zero"},
                {"index": 1, "source": "A2", "verdict": "unproven", "reason": "Unclear"},
            ]},
        ]
        report = service.create_review("org/repo", diff)["report"]
        self.assertEqual(["behavior-reviewer", "contract-challenge"],
                         [call.args[0] for call in self.chat.call_args_list])
        self.assertEqual(["Empty cart costs one"], [item["title"] for item in report["findings"]])
        self.assertEqual(1, report["execution"]["gates"]["accepted"])
        self.assertEqual(1, report["collaboration"]["manual_review"])
        self.assertNotIn("Unclear case", json.dumps(report))

    def test_provider_failure_does_not_echo_provider_message(self):
        self.chat.side_effect = RuntimeError("provider echoed private text")
        code, response = self.cli("--contracts")
        self.assertEqual(1, code)
        self.assertNotIn("private text", str(response))

    def test_unreviewed_and_invalid_are_not_clean_reviews(self):
        service = self.service()
        for name, files, invalid in (("generated.py", [], 0), ("cart.py", ["cart.py"], 1)):
            with self.subTest(name=name):
                self.chat.return_value = {"findings": [{"anchor": "A1"}]}
                self.chat.side_effect = None
                task = service.create_review("org/repo", DIFF.replace("cart.py", name))
                report = task["report"]
                self.assertEqual("SUCCESS", task["state"])
                self.assertEqual(files, report["files_reviewed"])
                self.assertEqual("unknown", report["risk"])
                self.assertEqual(invalid, report["collaboration"]["invalid"])
                self.assertEqual("incomplete", report["collaboration"]["quality"])
                self.assertNotIn("no actionable", to_markdown(report).lower())

    def test_timeout_preserves_json_error_contract(self):
        with patch("evoagent.contract_runtime.review_contracts",
                   side_effect=subprocess.TimeoutExpired(["git", "private path"], 10)):
            code, response = self.cli("--contracts")
        self.assertEqual((1, "error"), (code, response["status"]))
        self.assertNotIn("private path", str(response))

    def test_removals_without_added_lines_show_unsupported_coverage(self):
        diff = "--- a/cart.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old()\n"
        service = self.service()
        report = service.create_review("org/repo", diff)["report"]
        output = io.StringIO()
        code = main(["review", "--format", "json", "--contracts"], environ=ENV,
                    stdin=io.StringIO(diff), stdout=output, stderr=io.StringIO())
        self.assertEqual(code, 0)
        for result in (report, json.loads(output.getvalue())):
            self.assertEqual("incomplete", result["collaboration"]["quality"])
            self.assertEqual(1, result["collaboration"]["coverage"]["removed_only"])
        self.assertNotIn("No actionable", to_markdown(report))
        self.chat.assert_not_called()

    def test_over_budget_final_call_cannot_return_a_success_report(self):
        def overrun(role, system, user, ledger, max_tokens):
            ledger.record_model(role, "fake", "offline", {"prompt_tokens": 8000, "completion_tokens": 7}, 20)
            return {"findings": []}
        self.chat.side_effect = overrun
        code, response = self.cli("--contracts")
        self.assertEqual((1, "error"), (code, response["status"]))

    def test_invalid_transport_shape_is_not_cached_on_resume(self):
        service = self.service()
        service.queue.submit = Mock()
        service.enqueue_review("org/repo", DIFF)
        scheduled = service.queue.submit.call_args.args[0]
        self.chat.side_effect = [{"wrong": []}, {"findings": []}]
        with self.assertRaises(ValueError):
            service._process_queued(scheduled)
        service._process_queued(scheduled)
        self.assertEqual(2, self.chat.call_count)
        report = service.store.get(scheduled["task_id"])["report"]
        self.assertEqual(1, report["execution"]["failed_model_calls"])

    def test_contract_review_does_not_participate_in_legacy_rollout(self):
        service = self.service()
        service.releases = Mock(wraps=service.releases)
        service.create_review("org/repo", DIFF)
        self.chat.side_effect = ValueError("malformed")
        with self.assertRaises(ValueError):
            service.create_review("org/repo", DIFF)
        service.releases.assignment.assert_not_called()
        service.releases.observe.assert_not_called()

    def test_pending_is_private_and_keeps_prior_finding_active(self):
        service = self.service()
        finding = Finding("TOTAL", Severity.LOW, "Total", "Wrong total", "cart.py", 1, "new()", "", "")
        clear = dict(drafts=[], invalid=[], manual_review=[], duplicates=0, reviewed_paths=["cart.py"],
                     coverage={"assigned": 1, "total": 1})
        uncertain = dict(clear, drafts=[{"path": "cart.py", "line": 1, "explanation": "private input"}],
                         manual_review=[{"index": 0, "reasons": ["private cause"]}],
                         decisions=[{"index": 0, "verdict": "unproven", "reason": "private reason"}])
        with patch("evoagent.contract_runtime.review_contracts",
                   side_effect=[([finding], clear), ([], uncertain), ([], clear)]):
            service.create_review("org/repo", DIFF, 1)
            result = service.create_review("org/repo", DIFF, 1)
            self.assertEqual(["ACTIVE"], [s["status"] for s in service.store.load_finding_states(
                "org/repo", 1).values()])
            report = result["report"]
            self.assertEqual("pending", report["collaboration"]["quality"])
            self.assertNotIn("private", json.dumps(report))
            verification = service.pending_verification(result["task_id"], "default")
            self.assertIn("private cause", str(verification))
            self.assertIn("private input", str(verification))
            self.assertIn("private reason", str(verification))
            service.create_review("org/repo", DIFF, 1)
        self.assertEqual(["RESOLVED"], [s["status"] for s in service.store.load_finding_states(
            "org/repo", 1).values()])

    def test_api_ignores_request_supplied_local_root_and_checkpoints_public_counts(self):
        service = self.service()
        with patch("evoagent.contract_runtime.review_contracts") as engine:
            engine.return_value = [], {
                "drafts": [{"title": "private text", "path": "cart.py", "line": 1}],
                "invalid": [], "duplicates": 0,
                "manual_review": [{"index": 0, "reasons": ["private text"]}], "rejected": [],
            }
            result = service.create_review("org/repo", DIFF, repository_root=str(Path.cwd()),
                                           base_sha=BASE, head_sha=HEAD)
        self.assertIsNone(engine.call_args.kwargs["repository_root"])
        self.assertTrue(engine.call_args.kwargs["behavioral"])
        report = result["report"]
        self.assertEqual("contract-reviewer", report["reviewer"])
        self.assertEqual(1, report["collaboration"]["manual_review"])
        self.assertIn("pending verification", report["summary"])
        self.assertEqual([{"path": "cart.py", "line": 1}], report["collaboration"]["pending_locations"])
        self.assertNotIn("private text", json.dumps(report))
        self.assertNotIn("No actionable issue", to_markdown(report))
        summary = service.reviewer.collaboration_summary(result["task_id"])
        self.assertEqual(summary["collaboration"], report["collaboration"])
        with self.assertRaisesRegex(ValueError, "enabled_agents"):
            service.create_review("org/repo", DIFF, enabled_agents=["lead"])

    def test_webhook_and_queue_keep_existing_revision_reuse(self):
        service = self.service()
        service.queue.submit = Mock()
        service.github = Mock()
        service.github.fetch_diff.return_value = DIFF
        pull = {"base": {"sha": BASE}, "head": {"sha": HEAD},
                "diff_url": "https://github.com/org/repo/pull/1.diff"}
        service.github.get_pull_request.return_value = pull
        payload = {"action": "synchronize", "number": 1, "repository": {"full_name": "org/repo"},
                   "pull_request": pull}
        task = service.handle_github_pull_request(payload, "first", "first")
        service._process_queued(service.queue.submit.call_args.args[0])
        report = service.store.get(task["task_id"])["report"]
        self.assertEqual("contract-reviewer", report["reviewer"])
        markdown = to_markdown(report)
        self.assertIn("behavior-reviewer", markdown)
        self.assertIn("no-bound-checkout", markdown)
        self.assertEqual(HEAD, report["collaboration"]["review_scope"]["head_sha"])
        self.assertEqual("patch", report["execution"]["repository_context"]["mode"])
        self.assertTrue(service.handle_github_pull_request(payload, "next", "next")["reused"])
        service.queue.submit.assert_called_once()

    def test_model_change_invalidates_github_revision_and_incremental_anchor(self):
        service = self.service()
        service.queue.submit = Mock()
        service.github = Mock()
        service.github.fetch_diff.return_value = DIFF

        def submit(service, delivery, head=HEAD):
            pull = {"base": {"sha": BASE}, "head": {"sha": head},
                    "diff_url": "https://github.com/org/repo/pull/1.diff"}
            service.github.get_pull_request.return_value = pull
            payload = {"action": "synchronize", "number": 1, "repository": {"full_name": "org/repo"},
                       "pull_request": pull}
            return service.handle_github_pull_request(payload, delivery, delivery)

        first = submit(service, "old")
        service._process_queued(service.queue.submit.call_args.args[0])
        changed = ReviewService(replace(service.settings, llm_model="new-model"))
        self.addCleanup(changed.close)
        changed.queue.submit = Mock()
        changed.github = service.github
        again = submit(changed, "new")
        self.assertNotEqual(first["task_id"], again["task_id"])
        self.assertFalse(again["reused"])
        follow = submit(changed, "new-head", "c" * 40)
        changed._process_queued(changed.queue.submit.call_args.args[0])
        changed.github.compare_commits.assert_not_called()
        runtime = changed.store.get(follow["task_id"])["report"]["execution"]["runtime"]
        self.assertEqual(("new-model", "patch", "behavior-v2"),
                         (runtime["model"], runtime["context_mode"], runtime["review_version"]))
        self.assertTrue(runtime["code_version"])
        self.assertNotIn(str(Path.cwd()), str(runtime))

    def test_completed_execution_checkpoint_requires_same_profile(self):
        service = self.service()
        service.queue.submit = Mock()
        service.harness.runtime.node_retries = 0
        service.enqueue_review("org/repo", DIFF)
        scheduled = service.queue.submit.call_args.args[0]
        with patch.object(service.harness, "_reviewing", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                service._process_queued(scheduled)
        changed = ReviewService(replace(service.settings, agent_token_budget=9000))
        self.addCleanup(changed.close)
        changed._process_queued(scheduled)
        self.assertEqual(2, self.chat.call_count)
        runtime = changed.store.get(scheduled["task_id"])["report"]["execution"]["runtime"]
        self.assertEqual(9000, runtime["budgets"]["agent_token_budget"])

    def test_legacy_session_cannot_restore_after_context_budget_change(self):
        original = enable_agentic_service(self.service(contract_review=False))
        original.queue.submit = Mock()
        original.harness.runtime.node_retries = 0
        original.enqueue_review("org/repo", DIFF)
        scheduled = original.queue.submit.call_args.args[0]
        with patch.object(original.harness, "_reviewing", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                original._process_queued(scheduled)
        changed = enable_agentic_service(ReviewService(replace(
            original.settings, agent_context_input_tokens=16000,
        )))
        self.addCleanup(changed.close)
        with patch.object(changed.chat_client, "complete_json", wraps=changed.chat_client.complete_json) as chat:
            changed._process_queued(scheduled)
        self.assertGreater(chat.call_count, 0)

    def test_checkout_needs_matching_repository_clean_head_and_matching_patch(self):
        root = str(Path.cwd())
        service = self.service(contract_repository="org/repo", contract_checkout=root)
        trace = {"drafts": [], "invalid": [], "manual_review": [], "duplicates": 0, "rejected": []}
        with patch("evoagent.contract_runtime.review_contracts", return_value=([], trace)) as engine, \
                patch("evoagent.contract_runtime.subprocess.check_output") as git:
            for repo, head, dirty, source, expected in (
                ("other/repo", HEAD, b"", DIFF, None),
                ("org/repo", BASE, b"", DIFF, None),
                ("org/repo", HEAD, b" M cart.py", DIFF, None),
                ("org/repo", HEAD, b"", DIFF.replace("new", "different"), None),
                ("org/repo", HEAD, b"", DIFF, root),
            ):
                with self.subTest(repo=repo, head=head, dirty=dirty, source=source):
                    git.side_effect = [head.encode(), dirty, source.encode()]
                    result = service.create_review(repo, DIFF, base_sha=BASE, head_sha=HEAD)
                    self.assertEqual(expected, engine.call_args.kwargs["repository_root"])
                    scope = result["report"]["execution"]["repository_context"]
                    self.assertEqual(bool(expected), scope["available"])
                    if expected is None:
                        self.assertTrue(scope["reason"])
                    self.assertNotIn(root, str(scope))
