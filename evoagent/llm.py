"""Small OpenAI-compatible JSON client with auditable usage accounting."""
import json
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional
from contextlib import nullcontext

from .telemetry import ExecutionLedger


def _decode_json_object(content: Any) -> Dict[str, Any]:
    """Decode one JSON object from a model response with harmless wrappers."""
    text = str(content or "").strip()
    if not text:
        raise ValueError("model returned empty content")
    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        result = json.loads(text[start:end + 1])
    if not isinstance(result, dict):
        raise ValueError("model JSON root is not an object")
    return result


class JsonChatClient:
    accounts_attempts = True

    def __init__(
        self, base_url: str, api_key: str, model: str,
        provider: str = "openai-compatible", timeout: int = 60,
        extra_headers: Optional[Dict[str, str]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.provider = provider
        self.timeout = timeout
        self.extra_headers = dict(extra_headers or {})

    def complete_json(
        self, role: str, system: str, user: str,
        ledger: Optional[ExecutionLedger] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
        }
        # DeepSeek V4 reasoning tokens share the completion budget. Structured
        # Agent actions must remain parseable, so disable hidden thinking for
        # this provider instead of allowing the JSON payload to be truncated.
        if self.provider == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        headers.update(self.extra_headers)
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        for attempt in (1, 2):
            reservation = ledger.attempt(self, role, system, user, max_tokens, attempt) if ledger else nullcontext()
            with reservation:
                timeout = min(self.timeout, ledger.budget.remaining_seconds()) if ledger and ledger.budget else self.timeout
                started = time.monotonic()
                usage = {}
                try:
                    with urllib.request.urlopen(request, timeout=timeout) as response:
                        body = json.loads(response.read().decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("unexpected response")
                    if isinstance(body.get("usage"), dict):
                        usage = body["usage"]
                    result = _decode_json_object(body["choices"][0]["message"]["content"])
                except (urllib.error.URLError, OSError, socket.timeout, ValueError,
                        KeyError, IndexError, TypeError) as exc:
                    retry = attempt == 1 and isinstance(exc, (ValueError, KeyError, IndexError, TypeError))
                    message = "%s request failed (%s)" % (self.provider, type(exc).__name__)
                    if isinstance(exc, urllib.error.HTTPError):
                        message = "%s API returned HTTP %d" % (self.provider, exc.code)
                        exc.close()
                    if ledger:
                        ledger.record_model(role, self.provider, self.model, usage,
                                            int((time.monotonic()-started)*1000), False,
                                            message, error_kind=type(exc).__name__)
                    if not retry:
                        raise RuntimeError(message) from exc
                    continue
                if ledger:
                    ledger.record_model(role, self.provider, self.model, usage,
                                        int((time.monotonic()-started)*1000))
                return result
