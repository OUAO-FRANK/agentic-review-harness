"""Small OpenAI-compatible JSON client with auditable usage accounting."""
import json
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from http.client import HTTPException
from typing import Any, Dict, Optional

from .telemetry import ExecutionLedger


class ModelRequestError(RuntimeError):
    """A provider failure safe to persist without the request, URL or response."""

    def __init__(self, kind: str, status: Optional[int] = None):
        if kind not in ("http", "network", "response"):
            raise ValueError("Unknown model failure category")
        self.kind = kind
        self.status = status if kind == "http" and type(status) is int and 100 <= status <= 599 else None
        self.retryable = self.status not in {400, 401, 402, 403, 404, 413, 422}
        reason = f"HTTP {self.status}" if self.status is not None else kind
        super().__init__(f"Model request failed ({reason})")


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
        self.require_model_match = False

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
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        # urllib copies regular headers to redirects, including cross-origin ones.
        request.add_unredirected_header("Authorization", "Bearer " + self.api_key)
        for name, value in self.extra_headers.items():
            request.add_unredirected_header(name, value)
        for attempt in (1, 2):
            reservation = ledger.attempt(self, role, system, user, max_tokens, attempt) if ledger else nullcontext()
            with reservation:
                timeout = min(self.timeout, ledger.budget.remaining_seconds()) if ledger and ledger.budget else self.timeout
                started = time.monotonic()
                usage = {}
                try:
                    with urllib.request.urlopen(request, timeout=timeout) as response:
                        if self.require_model_match and getattr(response, "url", request.full_url) != request.full_url:
                            raise ValueError("redirected model response")
                        body = json.loads(response.read().decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("unexpected response")
                    if isinstance(body.get("usage"), dict):
                        usage = body["usage"]
                    if self.require_model_match and body.get("model") != self.model:
                        raise ValueError("unexpected response model")
                    result = _decode_json_object(body["choices"][0]["message"]["content"])
                except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError) as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        failure = ModelRequestError("http", exc.code)
                        exc.close()
                    elif isinstance(exc, (OSError, HTTPException)):
                        failure = ModelRequestError("network")
                    else:
                        failure = ModelRequestError("response")
                    if ledger:
                        ledger.record_model(role, self.provider, self.model, usage,
                                            int((time.monotonic()-started)*1000), False,
                                            str(failure), error_kind=failure.kind)
                    # Only malformed JSON gets an immediate retry. The workflow
                    # owns bounded retries for transient HTTP and network faults.
                    if failure.kind == "response" and attempt == 1:
                        continue
                    raise failure from None
                if ledger:
                    ledger.record_model(role, self.provider, self.model, usage,
                                        int((time.monotonic()-started)*1000))
                return result
