"""Small OpenAI-compatible JSON client with auditable usage accounting."""
import json
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from .context_manager import estimate_tokens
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
        self.before_retry = None

    @classmethod
    def from_config(cls, config: dict, timeout: int):
        if not config:
            raise ValueError("model review requires a configured model")
        return cls(
            str(config["base_url"]), str(config["api_key"]), str(config["model"]),
            str(config["provider"]), timeout, dict(config.get("headers") or {}),
        )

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
        for attempt in range(2):
            if attempt and self.before_retry:
                payload["max_tokens"] = self.before_retry()
            request = urllib.request.Request(
                self.base_url + "/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers, method="POST",
            )
            started = time.monotonic()
            message, content, usage = "", "", {}
            retry = False
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    body = json.loads(response.read().decode("utf-8"))
                if isinstance(body, dict):
                    usage = body.get("usage") or {}
                content = body["choices"][0]["message"]["content"]
                result = _decode_json_object(content)
            except urllib.error.HTTPError as exc:
                message = f"{self.provider} API returned HTTP {exc.code}"
            except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
                message = f"{self.provider} JSON request failed: {type(exc).__name__}"
                retry = attempt == 0 and isinstance(exc, (ValueError, KeyError, IndexError, TypeError))
            if ledger:
                ledger.record_model(
                    role, self.provider, self.model, usage,
                    int((time.monotonic() - started) * 1000), not message, message,
                    input_estimate=estimate_tokens(system) + estimate_tokens(user),
                    output_estimate=estimate_tokens(content) if content else payload.get("max_tokens", 0),
                )
            if not message:
                return result
            if not retry:
                raise RuntimeError(message)
