"""Per-review accounting for real model/tool calls and complete agent traces."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import math
import threading
import time
from typing import Any, Dict, List, Optional

from .metrics import metrics


@dataclass
class ModelCall:
    role: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Optional[float]
    duration_ms: int
    ok: bool
    error: str = ""
    usage_known: bool = True
    estimated_cost_usd: Optional[float] = None
    reported_cost_usd: Optional[float] = None
    error_kind: str = ""


@dataclass
class ToolCall:
    role: str
    tool: str
    arguments: Dict[str, Any]
    ok: bool
    duration_ms: int
    result_preview: str = ""
    error: str = ""


class ExecutionLedger:
    def __init__(
        self, mode: str, input_cost_per_million: float = 0.0,
        output_cost_per_million: float = 0.0,
    ):
        self.mode = mode
        self.input_cost_per_million = max(0.0, input_cost_per_million)
        self.output_cost_per_million = max(0.0, output_cost_per_million)
        self.started = time.monotonic()
        self.model_calls: List[ModelCall] = []
        self.tool_calls: List[ToolCall] = []
        self.agent_traces: Dict[str, List[Dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._local = threading.local()
        self.budget = None

    @property
    def priced(self):
        return self.input_cost_per_million > 0 and self.output_cost_per_million > 0

    @property
    def thread_tokens(self) -> int:
        """Meter synchronous role steps separately from the shared task quota."""
        return getattr(self._local, "tokens", 0)

    def call(self, client, role, system, user, *, max_tokens):
        if getattr(client, "accounts_attempts", False) is True or self.budget is None:
            return client.complete_json(role, system, user, self, max_tokens=max_tokens)
        with self.attempt(client, role, system, user, max_tokens, 1):
            return client.complete_json(role, system, user, self, max_tokens=max_tokens)

    @contextmanager
    def attempt(self, client, role, system, user, max_tokens, attempt):
        if self.budget is None:
            yield
            return
        # UTF-8 byte count plus framing is a conservative reservation, not billed usage.
        inputs = len(system.encode()) + len(user.encode()) + 128
        outputs = max_tokens or 4096
        price = None
        if self.priced:
            price = math.ceil((inputs*self.input_cost_per_million + outputs*self.output_cost_per_million)*1000)
        self._local.ticket = self.budget.reserve(role, attempt, inputs+outputs, price)
        started = time.monotonic()
        ok = False
        try:
            yield
            ok = True
        finally:
            if self._local.ticket:
                self.record_model(role, client.provider, client.model, {},
                                  int((time.monotonic()-started)*1000), ok, error_kind="unreported")

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        return round(
            input_tokens * self.input_cost_per_million / 1_000_000
            + output_tokens * self.output_cost_per_million / 1_000_000,
            8,
        )

    def record_model(
        self, role: str, provider: str, model: str, usage: Dict[str, Any],
        duration_ms: int, ok: bool = True, error: str = "", *, error_kind="",
    ) -> None:
        inputs = usage.get("prompt_tokens", usage.get("input_tokens"))
        outputs = usage.get("completion_tokens", usage.get("output_tokens"))
        known = all(type(n) is int and 0 <= n < 2**60 for n in (inputs, outputs))
        if not known:
            inputs = outputs = 0
        reported = usage.get("cost")
        if not (type(reported) in (int, float) and 0 <= reported < 1_000_000):
            reported = None
        estimated = self.estimate_cost(inputs, outputs) if self.priced and known else None
        call = ModelCall(
            role, provider, model, inputs, outputs, reported if reported is not None else estimated,
            int(duration_ms), bool(ok), str(error)[:1000], known, estimated, reported, error_kind,
        )
        self._local.tokens = self.thread_tokens + inputs + outputs
        with self._lock:
            self.model_calls.append(call)
        metrics.observe("model_request", call.duration_ms / 1000)
        ticket = getattr(self._local, "ticket", None)
        if ticket:
            self._local.ticket = None
            self.budget.store.settle(ticket, call)

    def record_tool(
        self, role: str, tool: str, arguments: Dict[str, Any], ok: bool,
        duration_ms: int, result: Any = "", error: str = "",
    ) -> None:
        preview = str(result)[:1000]
        call = ToolCall(
            role, tool, dict(arguments), bool(ok), int(duration_ms), preview,
            str(error)[:1000],
        )
        with self._lock:
            self.tool_calls.append(call)

    def trace(self, role: str, event: str, **detail) -> None:
        item = {
            "sequence": 0, "event": event,
            "elapsed_ms": int((time.monotonic() - self.started) * 1000), **detail,
        }
        with self._lock:
            values = self.agent_traces.setdefault(role, [])
            item["sequence"] = len(values) + 1
            values.append(item)

    def restore(self, summary: Dict[str, Any]) -> None:
        """Restore a checkpointed ledger before resuming an agentic session."""
        models = [
            ModelCall(**item) for item in summary.get("model_call_log") or []
            if isinstance(item, dict)
        ]
        tools = [
            ToolCall(**item) for item in summary.get("tool_call_log") or []
            if isinstance(item, dict)
        ]
        traces = {
            str(role): [dict(item) for item in values if isinstance(item, dict)]
            for role, values in (summary.get("agent_traces") or {}).items()
            if isinstance(values, list)
        }
        with self._lock:
            self.model_calls = models
            self.tool_calls = tools
            self.agent_traces = traces

    def summary(self, include_trace: bool = True) -> Dict[str, Any]:
        with self._lock:
            models = [asdict(item) for item in self.model_calls]
            tools = [asdict(item) for item in self.tool_calls]
            traces = {key: list(value) for key, value in self.agent_traces.items()}
        known = all(item["usage_known"] for item in models)
        inputs = sum(item["input_tokens"] for item in models)
        outputs = sum(item["output_tokens"] for item in models)

        def total(key):
            if any(item[key] is None for item in models):
                return None
            return round(sum(item[key] for item in models), 8)

        usage = self.budget.store.summary(self.budget.task, self.budget.tenant) if self.budget else None
        return {
            "mode": self.mode,
            "llm_calls": len(models),
            "tool_calls": len(tools),
            "input_tokens": inputs if known else None,
            "output_tokens": outputs if known else None,
            "total_tokens": inputs + outputs if known else None,
            "known_tokens": inputs + outputs,
            "unknown_usage_calls": sum(not item["usage_known"] for item in models),
            "cost_usd": total("cost_usd"),
            "estimated_cost_usd": total("estimated_cost_usd"),
            "reported_cost_usd": total("reported_cost_usd"),
            "usage": usage,
            "duration_ms": int((time.monotonic() - self.started) * 1000),
            "failed_model_calls": sum(not item["ok"] for item in models),
            "failed_tool_calls": sum(not item["ok"] for item in tools),
            "model_call_log": models,
            "tool_call_log": tools,
            "agent_traces": traces if include_trace else {},
        }
