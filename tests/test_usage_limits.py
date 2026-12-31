"""Budget enforcement tests use local protocol doubles. No provider is contacted."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from evoagent.llm import JsonChatClient
from evoagent.runtime import RuntimeBudgetExceeded, RuntimeCancelled
from evoagent.telemetry import ExecutionLedger
from test_direct_review import service_for, Responses, CHANGE, CANDIDATE, example


def reply(text="{}", usage=None):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": text}}], "usage": usage}).encode())


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def service(self, client, **rules):
        path = self.root / "policy.json"
        path.write_text(json.dumps({"defaults": rules}))
        return service_for(self, self.root, client, policy_file=str(path),
                           llm_input_cost_per_million=1, llm_output_cost_per_million=2)

    def test_missing_usage_is_unknown_and_provider_cost_is_separate(self):
        ledger = ExecutionLedger("agentic", 1, 2)
        ledger.record_model("direct", "fixture", "stub", {"prompt_tokens": 10, "completion_tokens": 3,
                                                         "cost": 0.01}, 2)
        result = ledger.summary()
        self.assertEqual(result["estimated_cost_usd"], 0.000016)
        self.assertEqual(result["reported_cost_usd"], 0.01)
        ledger.record_model("clarify", "fixture", "stub", {}, 1)
        result = ledger.summary()
        self.assertIsNone(result["total_tokens"])
        self.assertIsNone(result["cost_usd"])
        self.assertEqual(result["unknown_usage_calls"], 1)
        self.assertEqual(result["known_tokens"], 13)

    def test_cap_preserves_initial_candidate_and_static_proof(self):
        raw = dict(CANDIDATE, caller_line=None)
        client = Responses({"findings": [raw]})
        service = self.service(client, max_calls=1)
        with patch("evoagent.review.workspace.capture", return_value=example(
                new="def first(items):\n    # now assume nonempty\n    return items[0]\n")):
            result = service.create_review("team/app", CHANGE)
        report = result["report"]
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(report["execution"]["candidates"][0]["raw"], raw)
        self.assertIn("call-budget", report["execution"]["coverage"]["reasons"])
        self.assertEqual(report["findings"][0]["source"], "behavior")
        self.assertEqual(report["execution"]["usage"]["calls"], 1)

    def test_second_http_attempt_is_also_charged_and_a_zero_cap_sends_nothing(self):
        client = JsonChatClient("http://127.0.0.1", "", "fixture")
        service = self.service(client, max_calls=1)
        with patch("urllib.request.urlopen", side_effect=[reply("not-json")]) as send:
            result = service.create_review("org/app", CHANGE)
        self.assertEqual(send.call_count, 1)
        execution = result["report"]["execution"]
        self.assertIn("call-budget", execution["coverage"]["reasons"])
        self.assertEqual(execution["failed_model_calls"], 1)
        self.assertIsNone(execution["total_tokens"])
        service = self.service(client, max_tokens=0)
        with patch("urllib.request.urlopen") as send:
            result = service.create_review("org/b", CHANGE)
        send.assert_not_called()
        self.assertIn("token-budget", result["report"]["execution"]["coverage"]["reasons"])

    def test_retry_ledger_tracks_attempts_and_duration_without_raw_error_body(self):
        client = JsonChatClient("http://127.0.0.1", "", "fixture")
        service = self.service(client, max_calls=2)
        usage = {"prompt_tokens": 100, "completion_tokens": 5}
        with patch("urllib.request.urlopen", side_effect=[reply("not-json", usage),
                                                          reply('{"findings":[]}', usage)]) as send:
            result = service.create_review("org/app", CHANGE)
        self.assertEqual(send.call_count, 2)
        execution = result["report"]["execution"]
        self.assertEqual(execution["llm_calls"], 2)
        self.assertEqual(execution["failed_model_calls"], 1)
        self.assertEqual(execution["total_tokens"], 210)
        log = execution["usage"]["attempts"]
        self.assertEqual([x["attempt"] for x in log], [1, 2])
        self.assertEqual([x["status"] for x in log], ["failed", "ok"])
        self.assertNotIn("not-json", str(log))
        observed = service.operations("default")["usage"]
        self.assertEqual(observed["retries"], 1)
        self.assertEqual(observed["duration_ms"], sum(item["duration_ms"] for item in log))
        self.assertIsNone(service.operations("other")["usage"]["duration_ms"])

    def test_without_daily_limits_reservation_work_is_independent_of_team_history(self):
        store = self.service(Responses()).store
        for task in ("current", "earlier"):
            store.create(task, "org/app", 1, {}, "team")
        with store.usage.connect() as conn:
            conn.executemany("""INSERT INTO review_usage
                (ticket,task_id,tenant_id,repository,role,attempt,started,status,reserved_tokens)
                VALUES (?,'earlier','team','org/app','fixture',1,?,'ok',1)""",
                [(str(i), 9999999999) for i in range(1000)])
        from contextlib import contextmanager
        connect = store.usage.connect

        @contextmanager
        def bounded_query():
            with connect() as conn:
                # A scan of all 1,000 rows exceeds this instruction budget.
                conn.set_progress_handler(lambda: 1, 5000)
                try:
                    yield conn
                finally:
                    conn.set_progress_handler(None, 0)

        with patch.object(store.usage, "connect", bounded_query):
            store.usage.reserve("current", "team", "review", 1, 20, 100, {"max_calls": 1})
            with self.assertRaisesRegex(RuntimeBudgetExceeded, "call-budget"):
                store.usage.reserve("current", "team", "review", 2, 20, 100, {"max_calls": 1})

    def test_concurrent_reservation_cancel_and_unpriced_calls(self):
        service = self.service(Responses(), max_calls=2)
        store = service.store
        store.create("limited", "org/a", 1, {}, "team")
        config = {"max_calls": 2}
        def acquire(_):
            try:
                return store.usage.reserve("limited", "team", "direct", 1, 500, 1000, config)
            except RuntimeBudgetExceeded:
                return None
        with ThreadPoolExecutor(6) as pool:
            tickets = list(pool.map(acquire, range(8)))
        self.assertEqual(len([t for t in tickets if t]), 2)
        self.assertFalse(store.usage.summary("limited", "other")["calls"])
        with self.assertRaises(PermissionError):
            store.usage.reserve("limited", "other", "direct", 1, 100, 100, {})
        with self.assertRaisesRegex(RuntimeBudgetExceeded, "pricing"):
            store.usage.reserve("limited", "team", "direct", 1, 100, None, {"max_cost_usd": 2})
        service.cancel_task("limited", "team")
        with self.assertRaises(RuntimeCancelled):
            store.usage.reserve("limited", "team", "direct", 1, 100, 100, {})

    def test_deadline_is_checked_before_any_new_send(self):
        service = self.service(Responses({"findings": []}), max_calls=5)
        with patch("evoagent.usage.time.monotonic", return_value=500):
            binding = service.store.usage.bind("t", "team", {}, 10)
        with patch("evoagent.usage.time.monotonic", return_value=511):
            with self.assertRaisesRegex(RuntimeBudgetExceeded, "time-budget"):
                binding.remaining_seconds()

    def test_scoped_slots_limit_one_repository_but_allow_another(self):
        service = self.service(Responses(), repository_concurrency=1)
        with patch.object(service.queue, "submit") as submit:
            one = service.enqueue_review("t/app", CHANGE)
            delayed = service.enqueue_review("t/app", CHANGE)
            other = service.enqueue_review("t/lib", CHANGE)
        self.assertEqual([c.kwargs["message_id"] for c in submit.call_args_list],
                         [one["task_id"], other["task_id"]])
        self.assertEqual(service.store.dispatch.get(delayed["task_id"])["status"], "ready")

    def test_no_cost_limit_can_be_bypassed_by_an_earlier_unrelated_unpriced_attempt(self):
        service = self.service(Responses())
        usage = service.store.usage
        for task, repo in (("a", "t/lib"), ("b", "t/app")):
            service.store.create(task, repo, None, {}, "t")
        usage.reserve("a", "t", "direct", 1, 100, None, {})
        self.assertTrue(usage.reserve("b", "t", "direct", 1, 20, 3000, {"max_cost_usd": 0.01}))
        with self.assertRaisesRegex(RuntimeBudgetExceeded, "unknown-pricing"):
            usage.reserve("b", "t", "direct", 1, 20, 3000, {"tenant_cost_per_day": 0.01})

    def test_legacy_profile_stops_cleanly_if_first_request_exceeds_budget(self):
        from agentic_fake import enable_agentic_service
        from dataclasses import replace
        from evoagent.service import ReviewService
        service = self.service(Responses(), max_calls=0)
        classic = enable_agentic_service(ReviewService(replace(service.settings, review_profile="classic")))
        self.addCleanup(classic.close)
        report = classic.create_review("team/app", CHANGE)["report"]
        self.assertEqual(report["execution"]["coverage"]["reviewed"], 0)
        self.assertEqual(report["execution"]["llm_calls"], 0)
        self.assertIn("call-budget", report["execution"]["coverage"]["reasons"])
        self.assertEqual(report["risk"], "unknown")

    def test_live_alert_clears_on_dependency_recovery(self):
        service = self.service(Responses())
        with patch.object(service.queue, "probe", side_effect=RuntimeError("unavailable")):
            status = service.operations("default")
            self.assertIn("unavailable-queue", status["active_alerts"])
        self.assertNotIn("unavailable-queue", service.operations("default")["active_alerts"])
