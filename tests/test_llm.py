import json
import unittest
from unittest.mock import patch

from evoagent.diff_parser import parse_unified_diff
from evoagent.llm import JsonChatClient
from evoagent.telemetry import ExecutionLedger
from evoagent.reviewer import OpenAICompatibleReviewer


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
    def test_retry_charges_malformed_response_and_estimates_missing_usage(self):
        bad = _Response(b'{"choices":[{"message":{"content":""}}],'
                        b'"usage":{"prompt_tokens":42,"completion_tokens":10,"cost":0.1}}')
        good = _Response(b'{"choices":[{"message":{"content":"{}"}}]}')
        client = JsonChatClient("https://provider.invalid", "", "fake")
        ledger = ExecutionLedger("test", 1, 2)
        with patch("urllib.request.urlopen", side_effect=[bad, good]):
            client.complete_json("review", "Return JSON", "abc", ledger, max_tokens=200)
        usage = ledger.summary()
        self.assertEqual((2, 1), (usage["llm_calls"], usage["failed_model_calls"]))
        self.assertEqual(1, usage["estimated_model_calls"])
        self.assertGreater(usage["cost_usd"], 0.1)
        self.assertGreater(usage["total_tokens"], 52)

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
