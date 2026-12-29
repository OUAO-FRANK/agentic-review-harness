"""Checkpointed review workflow powered by the DiffLedger runtime."""
import threading
from typing import Any, Dict, Optional, TypedDict

from .diff_parser import ParsedDiff, iter_diff_lines, parse_unified_diff
from .models import ChangedLine, Finding, ReviewReport, Severity, TaskState, TraceEvent
from .reviewer import Reviewer
from .review_profile import fingerprint
from .runtime import (
    AgentRuntime, RuntimeBudgetExceeded, RuntimeCancelled, RuntimeNode,
)
from .store import TaskStore, utc_now


ALLOWED = {
    TaskState.PENDING: {TaskState.PLANNING, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.PLANNING: {TaskState.EXECUTING, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.EXECUTING: {TaskState.REVIEWING, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.REVIEWING: {TaskState.SUCCESS, TaskState.FAILED, TaskState.CANCELLED},
}


class RuntimeState(TypedDict, total=False):
    task_id: str
    repository: str
    pull_request: Optional[int]
    tenant_id: str
    diff: str
    parsed: Dict[str, Any]
    findings: list
    report: Dict[str, Any]


BudgetExceeded = RuntimeBudgetExceeded
TaskCancelled = RuntimeCancelled


class ReviewHarness:
    node_order = ("planning", "executing", "reviewing")

    def __init__(
        self, store: TaskStore, reviewer: Reviewer, max_steps: int = 8,
        timeout_seconds: int = 120, node_retries: int = 2, observability=None, profile_provider=None,
    ):
        self.store = store
        self.reviewer = reviewer
        self.max_steps = max_steps
        self.timeout_seconds = timeout_seconds
        self.node_retries = node_retries
        self.observability = observability
        self.profile_provider = profile_provider
        self.name = "evoagent-runtime"
        self._ctx = threading.local()
        self.runtime = AgentRuntime(max_steps, timeout_seconds, node_retries)

    def run(
        self, task_id: str, repository: str, pull_request: Optional[int], diff: str,
        tenant_id: str = "default", *, publication=None, finding_head=None,
    ) -> ReviewReport:
        task = self.store.get(task_id)
        if task and task.get("state") == TaskState.SUCCESS.value and task.get("report"):
            return self._report_from_dict(task["report"])
        scope = ((task or {}).get("input") or {}).get("review_scope")
        state: RuntimeState = {
            "task_id": task_id, "repository": repository,
            "pull_request": pull_request, "diff": diff, "tenant_id": tenant_id,
        }
        self._ctx.step = max([item["step"] for item in (task or {}).get("trace", [])] or [0])
        self._ctx.task_id = task_id
        checkpoints = self.store.load_checkpoints(task_id)
        executed = checkpoints.get("executing", {})
        self._ctx.profile = (
            self.profile_provider(tenant_id, repository, (task or {}).get("input") or {},
                                  diff if executed.get("status") == "completed" else None)
            if self.profile_provider else {}
        )
        key = self._review_key(diff)
        restore_execution = (
            executed.get("status") == "completed" and executed["state"].get("review_key") == key
        )
        reviewed = checkpoints.get("reviewing", {})
        restore_review = (
            restore_execution and reviewed.get("status") == "completed"
            and reviewed["state"].get("review_key") == key
        )
        self._ctx.state = TaskState.PENDING
        if checkpoints.get("planning", {}).get("status") == "completed":
            self._ctx.state = TaskState.PLANNING
        if restore_execution:
            self._ctx.state = TaskState.EXECUTING
        if restore_review:
            self._ctx.state = TaskState.REVIEWING
        try:
            if scope and not parse_unified_diff(diff).added_lines and not self._review_removals(diff):
                if self.store.is_cancelled(task_id):
                    raise TaskCancelled("Review cancelled")
                report = ReviewReport(repository, pull_request, "No added lines in the review range.", "unknown",
                                      reviewer=self.reviewer.name, collaboration={"quality": "incomplete"})
            else:
                result = self.runtime.execute(
                    state,
                    [
                        RuntimeNode("planning", self._planning),
                        RuntimeNode("executing", self._executing, restore=restore_execution),
                        RuntimeNode("reviewing", self._reviewing, restore=restore_review),
                    ],
                    task_id=task_id, checkpoint_store=self.store,
                    cancel_check=lambda: self.store.is_cancelled(task_id),
                    span_factory=self._span,
                )
                report = self._report_from_dict(result["report"])
            if scope:
                report.collaboration["review_scope"] = scope
            self._ctx.step += 1
            self.store.succeed(
                task_id, report,
                TraceEvent(self._ctx.step, TaskState.SUCCESS, "Review completed", utc_now()),
                publication=publication, finding_head=finding_head,
            )
            return report
        except TaskCancelled as exc:
            self._ctx.step += 1
            self.store.cancel(
                task_id, TraceEvent(self._ctx.step, TaskState.CANCELLED, str(exc), utc_now())
            )
            raise
        except Exception as exc:
            self._ctx.step += 1
            self.store.fail(
                task_id, str(exc),
                TraceEvent(self._ctx.step, TaskState.FAILED, "Review failed: %s" % exc, utc_now()),
            )
            try:
                self.store.record_failure_case(
                    task_id, "execution_error", {"error": str(exc)[:1000]}
                )
            except Exception:
                pass
            raise

    def resume(
        self, task_id: str, repository: str, pull_request: Optional[int], diff: str,
        tenant_id: str = "default",
    ) -> ReviewReport:
        return self.run(task_id, repository, pull_request, diff, tenant_id)

    def _review_removals(self, diff):
        return self.reviewer.name == "contract-reviewer" and any(
            kind == "new-file" for kind, _ in iter_diff_lines(diff)
        )

    def _planning(self, state: RuntimeState) -> Dict[str, Any]:
        parsed = parse_unified_diff(state["diff"])
        if not parsed.files and not parsed.added_lines and not self._review_removals(state["diff"]):
            raise ValueError("diff does not contain a valid unified diff with added lines")
        self._transition(TaskState.PLANNING, "Input accepted; preparing review plan")
        return {"parsed": self._serialize_parsed(parsed)}

    def _review_key(self, diff):
        client = getattr(self.reviewer, "client", None)
        return fingerprint(self.reviewer.name, getattr(client, "model", ""), self._ctx.profile, diff)

    def _executing(self, state: RuntimeState) -> Dict[str, Any]:
        parsed = self._deserialize_parsed(state["parsed"])
        self._transition(
            TaskState.EXECUTING, "Reviewing %d changed files" % len(parsed.files)
        )
        contextual = getattr(self.reviewer, "review_with_context", None)
        findings = (
            contextual(
                state["task_id"], state["diff"], parsed,
                repository=state["repository"], tenant_id=state.get("tenant_id", "default"),
            )
            if contextual else self.reviewer.review(state["diff"], parsed)
        )
        if self.reviewer.name == "contract-reviewer":
            summary = self.reviewer.collaboration_summary(state["task_id"])
            self._ctx.profile = summary.get("execution", {}).get("runtime", {})
        return {"findings": [item.to_dict() for item in findings], "review_key": self._review_key(state["diff"])}

    def _reviewing(self, state: RuntimeState) -> Dict[str, Any]:
        parsed = self._deserialize_parsed(state["parsed"])
        findings = [self._finding_from_dict(item) for item in state["findings"]]
        self._transition(
            TaskState.REVIEWING, "Validating and ranking %d findings" % len(findings)
        )
        risk = self._risk(findings)
        summary_reader = getattr(self.reviewer, "collaboration_summary", None)
        reviewer_summary = summary_reader(state["task_id"]) if summary_reader else {}
        if reviewer_summary and "run_mode" in reviewer_summary:
            collaboration = dict(reviewer_summary.get("collaboration") or {})
            run_mode = dict(reviewer_summary.get("run_mode") or {})
            components = list(reviewer_summary.get("components") or [])
            execution = dict(reviewer_summary.get("execution") or {})
            execution["gates"] = reviewer_summary.get("gates") or {}
            execution["rejected_findings"] = reviewer_summary.get("rejected_findings") or []
            execution["repository_context"] = reviewer_summary.get("repository_context") or {}
        else:
            collaboration = reviewer_summary or self._persisted_collaboration_summary(state["task_id"])
            run_mode, components, execution = {}, [], {}
        if self._ctx.profile:
            execution["runtime"] = self._ctx.profile
        groups = collaboration.get("review_groups")
        reviewed_files = (
            [path for group in groups for path in group["paths"]]
            if groups is not None else collaboration.get("reviewed_paths", parsed.files)
        )
        summary = self._summary(findings, len(reviewed_files), risk)
        if collaboration.get("quality") in {"pending", "incomplete"}:
            if risk == "low":
                risk = "unknown"
            pending = collaboration.get("manual_review", 0)
            coverage = collaboration.get("coverage", {})
            summary = (
                f"Reviewed {len(reviewed_files)} file(s). {len(findings)} confirmed finding(s), "
                f"{pending} pending verification."
            )
            if collaboration["quality"] == "incomplete":
                summary += (f" Incomplete review. Assigned {coverage.get('assigned', 0)}/"
                            f"{coverage.get('total', 0)} added lines, "
                            f"{coverage.get('excluded', 0)} excluded, "
                            f"{coverage.get('truncated', 0)} truncated, "
                            f"{coverage.get('removed_only', 0)} removal-only block(s), "
                            f"{collaboration.get('invalid', 0)} invalid draft(s).")
        report = ReviewReport(
            repository=state["repository"], pull_request=state.get("pull_request"),
            summary=summary, risk=risk,
            findings=findings, files_reviewed=reviewed_files, reviewer=self.reviewer.name,
            collaboration=collaboration,
            run_mode=run_mode, components=components, execution=execution,
        )
        return {"report": report.to_dict(), "review_key": self._review_key(state["diff"])}

    def _transition(self, target: TaskState, message: str) -> None:
        if target == self._ctx.state:
            return
        if target not in ALLOWED.get(self._ctx.state, set()):
            raise RuntimeError(
                "invalid state transition: %s -> %s" % (self._ctx.state.value, target.value)
            )
        self._ctx.step += 1
        self._ctx.state = target
        self.store.transition(
            self._ctx.task_id,
            TraceEvent(self._ctx.step, target, message, utc_now()),
        )

    def _span(self, name: str, attributes: Dict[str, Any]):
        if self.observability:
            return self.observability.span(
                name, str(attributes.get("task_id", "")), **attributes
            )
        from contextlib import nullcontext
        return nullcontext()

    @staticmethod
    def _serialize_parsed(parsed: ParsedDiff) -> Dict[str, Any]:
        return {
            "files": parsed.files,
            "added_lines": [
                {"path": item.path, "line": item.line, "content": item.content}
                for item in parsed.added_lines
            ],
        }

    @staticmethod
    def _deserialize_parsed(value: Dict[str, Any]) -> ParsedDiff:
        return ParsedDiff(
            list(value["files"]), [ChangedLine(**item) for item in value["added_lines"]]
        )

    @staticmethod
    def _finding_from_dict(value: Dict[str, Any]) -> Finding:
        item = dict(value)
        item["severity"] = Severity(item["severity"])
        return Finding(**item)

    @classmethod
    def _report_from_dict(cls, value: Dict[str, Any]) -> ReviewReport:
        return ReviewReport(
            repository=value["repository"], pull_request=value.get("pull_request"),
            summary=value["summary"], risk=value["risk"],
            findings=[cls._finding_from_dict(item) for item in value.get("findings", [])],
            files_reviewed=list(value.get("files_reviewed", [])),
            reviewer=value.get("reviewer", "unknown"),
            collaboration=dict(value.get("collaboration", {})),
            run_mode=dict(value.get("run_mode", {})),
            components=list(value.get("components", [])),
            execution=dict(value.get("execution", {})),
        )

    @staticmethod
    def _risk(findings) -> str:
        severities = {item.severity for item in findings}
        if Severity.CRITICAL in severities or Severity.HIGH in severities:
            return "high"
        if Severity.MEDIUM in severities:
            return "medium"
        return "low"

    @staticmethod
    def _summary(findings, file_count: int, risk: str) -> str:
        if not findings:
            return "Reviewed %d file(s); no actionable issue was detected in added lines." % file_count
        return "Reviewed %d file(s); found %d actionable issue(s). Overall risk: %s." % (
            file_count, len(findings), risk,
        )

    def _persisted_collaboration_summary(self, task_id: str) -> Dict[str, Any]:
        task = self.store.get(task_id) or {}
        messages = task.get("collaboration", [])
        if not messages:
            return {}
        kinds = [item.get("kind", "") for item in messages]
        roles = sorted({
            value for item in messages
            for value in (item.get("sender", ""), item.get("recipient", ""))
            if value and value not in {"all", "review-report"}
        })
        rounds = [
            int((item.get("content") or {}).get("round", 0))
            for item in messages
            if isinstance(item.get("content"), dict)
        ]
        final = next((
            item.get("content") or {} for item in reversed(messages)
            if item.get("kind") == "arbitration_decision"
        ), {})
        return {
            "protocol": "plan-challenge-revise-evidence-verify-arbitrate",
            "roles": roles,
            "planned_assignments": kinds.count("assignment"),
            "dialogue_rounds": max(rounds or [1]),
            "messages": len(messages),
            "retries": kinds.count("retry_request"),
            "handoffs": kinds.count("assignment_handoff"),
            "approved_findings": len(final.get("approved_findings", [])),
            "rejected_findings": len(final.get("rejected_findings", [])),
        }
