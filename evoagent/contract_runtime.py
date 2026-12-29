"""Opt-in behavior review for the CLI and the durable review harness."""

from copy import copy
from pathlib import Path
import subprocess
import time

from .config import Settings
from .context_manager import estimate_tokens
from .diff_parser import iter_diff_lines
from .llm import JsonChatClient
from .models import ComponentKind
from .modes import component, resolve_mode
from .review.incremental import normalize_sha
from .review.recall import review_contracts
from .review_profile import fingerprint, review_profile
from .reviewer import Reviewer
from .runtime import RuntimeBudgetExceeded, RuntimeCancelled
from .telemetry import ExecutionLedger


def _checkout_reason(root, base, head, diff):
    """GitHub full and incremental diffs are both relative to the merge base."""
    if not root:
        return "no-bound-checkout"
    if not base or not head or "0" * 40 in (base, head):
        return "missing-revisions"

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], timeout=10, stderr=subprocess.DEVNULL)

    def hunks(patch):
        # The index and diff --git metadata may vary with Git's abbreviation settings.
        return [item for item in iter_diff_lines(patch, strict=True) if item[0] != "boundary"]

    try:
        if git("rev-parse", "--show-prefix", "HEAD").strip() != head.encode():
            return "head-mismatch"
        if git("status", "--porcelain", "-uno"):
            return "tracked-changes"
        if diff is None:
            return ""
        patch = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", f"{base}...{head}", "--")
        if hunks(patch.decode("utf-8")) != hunks(diff):
            return "diff-mismatch"
    except (OSError, subprocess.SubprocessError, ValueError):
        return "checkout-unavailable"
    return ""


class _BoundedChat:
    """Check budgets before each model call, without truncating numbered evidence."""

    def __init__(self, settings, client, cancelled, responses=None, checkpoint=None):
        self.settings = settings
        self.client = copy(client)
        self.cancelled = cancelled
        self.responses = responses if responses is not None else {}
        self.checkpoint = checkpoint
        self.restored = 0

    def _limit(self, ledger, role, prompt, max_tokens):
        if self.cancelled and self.cancelled():
            raise RuntimeCancelled("Review cancelled")
        settings = self.settings
        calls = [call for call in ledger.model_calls if call.role == role]
        remaining = min(
            settings.timeout_seconds - (time.monotonic() - ledger.started),
            settings.agent_time_budget_seconds - sum(call.duration_ms for call in calls) / 1000,
        )
        used = sum(call.input_tokens + call.output_tokens for call in calls)
        limit = min(max_tokens, settings.agent_token_budget - used - prompt,
                    settings.agent_context_window_tokens - prompt)
        if remaining <= 0 or limit <= 0 or prompt > settings.agent_context_input_tokens:
            raise RuntimeBudgetExceeded(f"{role} exhausted the review budget")
        self.client.timeout = remaining
        return limit

    def complete_json(self, role, system, user, ledger, max_tokens):
        key = fingerprint(role, system, user, max_tokens)
        if key in self.responses:
            if self.cancelled and self.cancelled():
                raise RuntimeCancelled("Review cancelled")
            self.restored += 1
            return self.responses[key]
        prompt = estimate_tokens(system) + estimate_tokens(user)
        limit = self._limit(ledger, role, prompt, max_tokens)
        first = len(ledger.model_calls)
        started = time.monotonic()

        def retry_limit():
            nonlocal limit
            if self.checkpoint:
                self.checkpoint()
            limit = self._limit(ledger, role, prompt, max_tokens)
            return limit

        if isinstance(self.client, JsonChatClient):
            self.client.before_retry = retry_limit
        result = None
        try:
            result = self.client.complete_json(role, system, user, ledger, max_tokens=limit)
        except (RuntimeBudgetExceeded, RuntimeCancelled):
            raise
        except (RuntimeError, OSError):
            # Provider errors can echo the submitted code.
            raise RuntimeError("Contract review model request failed") from None
        finally:
            # Injected transports can omit usage entirely or provide a partial ledger row.
            if len(ledger.model_calls) == first:
                ledger.record_model(
                    role, getattr(self.client, "provider", ""), getattr(self.client, "model", ""), {},
                    int((time.monotonic() - started) * 1000), result is not None,
                    input_estimate=prompt, output_estimate=estimate_tokens(result) if result else limit,
                )
            for call in ledger.model_calls[first:]:
                if call.estimated:
                    calculated = call.cost_usd == ledger.estimate_cost(call.input_tokens, call.output_tokens)
                    call.input_tokens = call.input_tokens or prompt
                    call.output_tokens = call.output_tokens or (estimate_tokens(result) if result else limit)
                    if calculated:
                        call.cost_usd = ledger.estimate_cost(call.input_tokens, call.output_tokens)
            last = ledger.model_calls[-1]
            reusable = isinstance(result, dict) and isinstance(
                result.get("findings" if role == "behavior-reviewer" else "decisions"), list
            )
            if role == "behavior-reviewer" and not (reusable and len(result["findings"]) <= 6):
                last.ok = reusable = False
            calls = [call for call in ledger.model_calls if call.role == role]
            overrun = result is not None and (
                sum(c.input_tokens + c.output_tokens for c in calls) > self.settings.agent_token_budget
                or last.input_tokens + last.output_tokens > self.settings.agent_context_window_tokens
                or last.input_tokens > self.settings.agent_context_input_tokens
                or last.output_tokens > limit
                or sum(c.duration_ms for c in calls) > self.settings.agent_time_budget_seconds * 1000
                or time.monotonic() - ledger.started > self.settings.timeout_seconds
            )
            if overrun:
                last.ok = False
            if self.checkpoint:
                if reusable and last.ok:
                    self.responses[key] = result
                self.checkpoint()
        if overrun:
            raise RuntimeBudgetExceeded(f"{role} exceeded the review budget")
        return result


def _verification_notes(trace):
    votes = {vote["index"]: vote for vote in trace.get("decisions", ())}
    for pending in trace["manual_review"]:
        index = pending["index"]
        draft = trace["drafts"][index]
        vote = votes.get(index, {})
        yield {
            "index": index, "path": draft["path"], "line": draft["line"],
            "scenario": draft.get("explanation", ""), "test": draft.get("test", ""),
            "reasons": pending["reasons"], "decision": {
                key: vote[key] for key in ("verdict", "reason", "challenge", "outcome") if key in vote
            },
        }


class ContractReviewer(Reviewer):
    name = "contract-reviewer"

    def __init__(self, settings: Settings, client: JsonChatClient | None, store=None):
        self.settings = settings
        self.client = client
        self.store = store

    def review(self, diff, parsed):
        return self.run(diff)[0]

    def run(self, diff, *, root="", base_sha=None, head_sha=None, cancelled=None, capture_trace=None,
            _task_id=None):
        if self.client is None:
            raise ValueError("contract review requires a configured model")
        if len(diff.encode("utf-8")) > self.settings.max_diff_bytes:
            raise ValueError("diff exceeds maximum size")
        ledger = ExecutionLedger("agentic", self.settings.llm_input_cost_per_million,
                                 self.settings.llm_output_cost_per_million)
        base, head = normalize_sha(base_sha), normalize_sha(head_sha)
        reason = _checkout_reason(root, base, head, diff)
        facts = review_profile(self.settings, self.client, "patch" if reason else "checkout")
        key = fingerprint(facts["profile"], base, head, diff)
        responses = {}
        if _task_id:
            state = self.store.load_checkpoints(_task_id).get("contract-calls", {}).get("state", {})
            if state.get("key") == key:
                ledger.restore(state)
                ledger.started -= state["duration_ms"] / 1000
                responses.update(state["responses"])

        def checkpoint():
            usage = ledger.summary(include_trace=False)
            self.store.save_checkpoint(_task_id, "contract-calls", {
                "key": key, "responses": responses, "duration_ms": usage["duration_ms"],
                "model_call_log": usage["model_call_log"],
            }, "in_progress", usage["llm_calls"])

        chat = _BoundedChat(self.settings, self.client, cancelled, responses, checkpoint if _task_id else None)
        findings, trace = review_contracts(
            diff, chat, ledger,
            repository_root=None if reason else root, behavioral=True,
            base_sha=base or "0" * 40, head_sha=head or "0" * 40,
        )
        # Neither model drafts nor tool previews belong in a public report.
        usage = ledger.summary(include_trace=False)
        if capture_trace is not None:
            capture_trace.update(trace, model_call_log=usage["model_call_log"])
        execution = {key: usage[key] for key in (
            "llm_calls", "tool_calls", "input_tokens", "output_tokens", "total_tokens",
            "duration_ms", "cost_usd", "failed_model_calls", "failed_tool_calls", "estimated_model_calls",
        )}
        execution.update(runtime=facts, restored_model_calls=chat.restored)
        pending = [trace["drafts"][item["index"]] for item in trace["manual_review"]]
        coverage = trace.get("coverage", {})
        assigned = coverage.get("assigned", 0)
        incomplete = (
            not assigned or assigned != coverage.get("total") or trace["invalid"]
            or any(coverage.get(key) for key in ("excluded", "truncated", "removed_only"))
        )
        return findings, {
            "run_mode": resolve_mode("agentic", True).to_dict(),
            "components": [component(ComponentKind.LLM_AGENT, self.name),
                           component(ComponentKind.GATE, "evidence-gate")],
            "execution": execution,
            "gates": trace.get("gates", {}),
            "collaboration": {
                "protocol": "behavior-review",
                "roles": list(dict.fromkeys(call.role for call in ledger.model_calls)),
                "candidate_findings": len(trace["drafts"]), "duplicates": trace["duplicates"],
                "critic_decisions": [
                    {"index": vote["index"], "verdict": vote["verdict"]}
                    for vote in trace.get("decisions", ())
                ],
                "invalid": len(trace["invalid"]), "manual_review": len(pending),
                "pending_locations": [{"path": item["path"], "line": item["line"]} for item in pending],
                "assigned_lines": assigned, "coverage": coverage,
                "reviewed_paths": trace.get("reviewed_paths", []),
                "quality": "incomplete" if incomplete else "pending" if pending else "complete",
            },
            "repository_context": {
                "available": not reason, "mode": "patch" if reason else "checkout", "reason": reason,
            },
        }

    def checkout_root(self, tenant_id, repository):
        if (tenant_id == self.settings.default_tenant_id
                and repository == self.settings.contract_repository
                and Path(self.settings.contract_checkout).is_absolute()):
            return self.settings.contract_checkout
        return ""

    def review_with_context(self, task_id, diff, parsed, repository, tenant_id):
        options = self.store.get(task_id, tenant_id)["input"]
        root = self.checkout_root(tenant_id, repository)
        trace = {}
        findings, summary = self.run(
            diff, root=root, base_sha=options.get("base_sha"), head_sha=options.get("head_sha"),
            cancelled=lambda: self.store.is_cancelled(task_id), capture_trace=trace, _task_id=task_id,
        )
        self.store.save_checkpoint(task_id, "contract-verification", {"items": list(_verification_notes(trace))})
        self.store.save_checkpoint(task_id, "contract-summary", summary)
        return findings

    def collaboration_summary(self, task_id):
        checkpoint = self.store.load_checkpoints(task_id).get("contract-summary", {})
        return checkpoint.get("state", {})
