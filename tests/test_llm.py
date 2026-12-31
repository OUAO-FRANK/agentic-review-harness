import json
import tempfile
import traceback
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from evoagent.config import Settings
from evoagent.diff_parser import parse_unified_diff
from evoagent.llm import JsonChatClient, ModelRequestError
from evoagent.reviewer import OpenAICompatibleReviewer
from evoagent.service import ReviewService
from evoagent.telemetry import ExecutionLedger


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.payload


class JsonChatClientTests(unittest.TestCase):
    def test_single_reviewer_uses_shared_deepseek_request_and_response_handling(self):
        content = json.dumps({"findings": [{"path": "a.py", "line": 1, "title": "Incorrect total"}]})
        response = _Response(json.dumps({
            "choices": [{"message": {"content": f"```json\n{content}\n```"}}],
        }).encode())
        reviewer = OpenAICompatibleReviewer(
            "https://example.com/v1/", "test-key", "test-model", provider="deepseek",
            extra_headers={"X-Request-Source": "review"},
        )
        diff = "--- /dev/null\n+++ b/a.py\n@@ -0,0 +1 @@\n+total = 1\n"

        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            findings = reviewer.review(diff, parse_unified_diff(diff))

        self.assertEqual([("a.py", 1, "Incorrect total")], [
            (finding.path, finding.line, finding.title) for finding in findings
        ])
        request = urlopen.call_args.args[0]
        self.assertEqual("https://example.com/v1/chat/completions", request.full_url)
        self.assertEqual("review", request.get_header("X-request-source"))
        self.assertEqual({"type": "disabled"}, json.loads(request.data)["thinking"])

    def test_retries_and_extracts_json_object_from_wrapped_model_content(self):
        malformed = _Response(
            b'{"choices":[{"message":{"content":""}}]}'
        )
        wrapped = _Response(
            b'{"choices":[{"message":{"content":"Here is the result:\\n{\\"action\\":\\"final\\"}\\n"}}]}'
        )
        client = JsonChatClient(
            "https://api.deepseek.com", "test-key", "deepseek-v4-pro",
            provider="deepseek",
        )

        with patch("urllib.request.urlopen", side_effect=[malformed, wrapped]) as urlopen:
            result = client.complete_json("lead", "Return JSON.", "{}")

        self.assertEqual({"action": "final"}, result)
        self.assertEqual(2, urlopen.call_count)

    def test_deepseek_disables_thinking_for_structured_agent_output(self):
        response = _Response(
            b'{"choices":[{"message":{"content":"{\\"action\\":\\"final\\"}"}}]}'
        )
        client = JsonChatClient(
            "https://api.deepseek.com", "test-key", "deepseek-v4-pro",
            provider="deepseek",
        )

        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            result = client.complete_json("lead", "Return JSON.", "{}")

        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertEqual({"action": "final"}, result)
        self.assertEqual({"type": "disabled"}, payload["thinking"])

    def test_non_deepseek_provider_does_not_receive_deepseek_thinking_option(self):
        response = _Response(
            b'{"choices":[{"message":{"content":"{\\"action\\":\\"final\\"}"}}]}'
        )
        client = JsonChatClient(
            "https://example.com/v1", "test-key", "custom-model",
            provider="custom",
        )

        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            client.complete_json("lead", "Return JSON.", "{}")

        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertNotIn("thinking", payload)


def _reply(content):
    return _Response(json.dumps({
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3},
    }).encode())


def _rejected(status):
    return HTTPError("https://offline.invalid/private-url", status, "private-reason", {}, None)


class ModelFailureTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = Settings.from_env({
            "EVOAGENT_DB_PATH": str(folder / "review.db"),
            "EVOAGENT_REVIEW_ENGINE": "agentic", "EVOAGENT_REVIEW_PROFILE": "classic",
            "EVOAGENT_MEMORY_ENABLED": "false", "EVOAGENT_SKILLS_DIR": str(folder / "skills"),
            "EVOAGENT_LLM_PROVIDER": "deepseek", "EVOAGENT_LLM_BASE_URL": "https://offline.invalid",
            "EVOAGENT_DEEPSEEK_API_KEY": "test-only", "EVOAGENT_LLM_MODEL": "test",
        })
        self.service = self.enterContext(closing(ReviewService(settings)))
        self.service.reviewer.pipeline.workers.max_concurrent_groups = 1
        self.send = self.enterContext(patch("urllib.request.urlopen"))
        self.ok = _reply('{"action":"final","findings":[],"decisions":[],"accepted_finding_indices":[]}')

    def review(self, groups=1):
        diff = "".join(f"--- a/{i}/v.py\n+++ b/{i}/v.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
                       for i in range(groups))
        return self.service.create_review("team/repo", diff, 1, base_sha="a" * 40, head_sha="b" * 40)

    def test_permanent_http_failure_stops_at_one_attempt(self):
        for code in (400, 401, 402, 403, 404, 413, 422):
            with self.subTest(code=code):
                self.send.reset_mock()
                self.send.side_effect = _rejected(code)
                with self.assertRaises(ModelRequestError) as raised:
                    self.review()
                self.assertEqual(1, self.send.call_count)
                self.assertEqual(("http", code, False), (
                    raised.exception.kind, raised.exception.status, raised.exception.retryable,
                ))

    def test_permanent_worker_failure_keeps_successful_group_and_stops_dispatch(self):
        self.send.side_effect = [self.ok, self.ok, self.ok, _rejected(402)] + [self.ok] * 10
        with self.assertRaises(ModelRequestError) as raised:
            self.review(groups=3)
        self.assertEqual(4, self.send.call_count)
        self.assertEqual(402, raised.exception.status)
        store = self.service.store
        task, = store.list_tasks()
        checkpoints = store.load_checkpoints(task["id"])
        groups = [row for name, row in checkpoints.items() if name.startswith("review-group-")]
        self.assertCountEqual(["completed", "failed"], [row["status"] for row in groups])
        self.assertNotIn("private-", json.dumps(checkpoints))
        usage = store.usage.summary(task["id"], "default")
        self.assertEqual((4, 1), (usage["calls"], usage["unknown"]))

    def test_transient_worker_failure_can_recover_or_propagate_after_retries(self):
        self.send.side_effect = [self.ok, _rejected(429)] + [self.ok] * 8
        run = self.review()["report"]["execution"]
        self.assertEqual((6, 1), (run["llm_calls"], run["failed_model_calls"]))
        self.send.reset_mock()
        self.send.side_effect = [self.ok, _rejected(503), self.ok, _rejected(503), _rejected(503)]
        with self.assertRaises(ModelRequestError) as raised:
            self.review()
        self.assertEqual(5, self.send.call_count)
        self.assertEqual(503, raised.exception.status)

    def test_untrusted_errors_are_classified_without_disclosing_content(self):
        for response, kind, attempts in (
            (URLError("private-transport"), "network", 1),
            (_reply("private-response"), "response", 2),
            (_rejected("private-code"), "http", 1),
            (_rejected(True), "http", 1),
            (_rejected(700), "http", 1),
        ):
            with self.subTest(kind=kind):
                ledger = ExecutionLedger("agentic")
                self.send.side_effect = [response] * attempts
                with self.assertRaises(ModelRequestError) as raised:
                    self.service.chat_client.complete_json("lead", "JSON", "{}", ledger)
                failure = raised.exception
                self.assertEqual((kind, None), (failure.kind, failure.status))
                self.assertNotIn("private-", "".join(traceback.format_exception(failure)))
                self.assertNotIn("private-", json.dumps(ledger.summary()))
                self.assertEqual(attempts, len(ledger.model_calls))
                if kind == "response":
                    self.assertEqual(20, ledger.summary()["total_tokens"])
