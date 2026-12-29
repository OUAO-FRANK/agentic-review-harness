import hashlib
import logging
import os
import re
import uuid
from typing import Any, Dict, Optional

from .agentic_core import AgenticReviewer
from .auth import AuthManager
from .config import Settings
from .context_manager import ContextManager
from .contract_runtime import ContractReviewer, _checkout_reason
from .evolution import EvolutionEngine
from .evolution_v2 import RootCauseEvolutionGenerator
from .fixer import SafeFixer
from .patching import SuggestionOnlyFixer, VerifiedPatchFixer
from .github import GitHubAppAuthenticator, GitHubClient
from .harness import ReviewHarness
from .metrics import metrics
from .llm import JsonChatClient
from .modes import RunMode
from .memory import MemoryManager
from .models import ReviewReport, TaskState, TraceEvent
from .observability import AlertManager, Observability
from .postgres_store import create_store
from .publication_outbox import PublicationWorker
from .review.incremental import StalePullRequest, normalize_sha, pull_revision, revision_task_id, select_diff
from .review_profile import review_profile
from .reviewer import (
    OpenAICompatibleReviewer, ReliabilityRuleReviewer, SecurityRuleReviewer,
)
from .skills import AgentSkill, SkillRegistry
from .skill_evolution import AgentSkillReplayReviewer, SkillEvolutionEngine, validate_artifact
from .store import utc_now
from .task_queue import PermanentTaskError, TaskQueue
from .rollout import ReleaseManager
from .verifier import RepairVerifier


log = logging.getLogger(__name__)


def _diff_metadata(diff: str) -> dict:
    encoded = diff.encode("utf-8")
    return {"diff_bytes": len(encoded), "diff_sha256": hashlib.sha256(encoded).hexdigest()}


class ReviewService:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.validate_evolution()
        self.llm_config = settings.resolved_llm()
        self.store = create_store(settings.database_url, settings.db_path)
        self.memory = MemoryManager(
            self.store, settings.memory_enabled, settings.memory_recall_limit,
            settings.memory_working_ttl_seconds,
        )
        self.context_manager = ContextManager(
            settings.agent_context_window_tokens,
            settings.agent_context_input_tokens,
            settings.context_diff_token_budget,
            settings.context_observation_token_budget,
            settings.context_recent_observations,
            settings.context_map_chunk_tokens,
        )
        self.observability = Observability(settings.otel_service_name, settings.otel_endpoint)
        self.registry = SkillRegistry(settings.skills_dir)
        self.registry.register(
            "security-review", SecurityRuleReviewer(),
            "1.0.0", "Security, injection and secret detection",
        )
        self.registry.register(
            "reliability-review", ReliabilityRuleReviewer(),
            "1.0.0", "Reliability and observability review",
        )
        if self.llm_config:
            active = self.store.get_active_skill_version("llm-review")
            self.registry.register(
                "llm-review",
                self._build_llm_reviewer(active["prompt"] if active else ""),
                "1.0.0", "Context-aware AI code review via %s" % self.llm_config["provider"],
            )
        self.registry.reload()
        self.chat_client = (
            JsonChatClient.from_config(self.llm_config, settings.timeout_seconds) if self.llm_config else None
        )
        self.reviewer = self._build_agentic_reviewer()
        self.harness = ReviewHarness(
            self.store, self.reviewer, settings.max_steps, settings.timeout_seconds,
            observability=self.observability, profile_provider=self._review_profile,
        )
        self.github = GitHubClient(settings.github_token)
        repair_verifier = RepairVerifier(
            settings.repair_test_command, settings.repair_verify_timeout_seconds
        )
        self.fixer = (
            VerifiedPatchFixer(self.chat_client, repair_verifier)
            if self.chat_client else SuggestionOnlyFixer()
        )
        self.auth = AuthManager(
            self.store, settings.auth_secret, settings.session_ttl_seconds,
            settings.bootstrap_admin_username, settings.bootstrap_admin_password,
            settings.default_tenant_id,
        )
        self.releases = ReleaseManager(self.store)
        self.alerts = AlertManager(
            self.store, settings.alert_failure_rate, settings.alert_min_samples
        )
        self.evolution = EvolutionEngine(
            self.store,
            reviewer_factory=self._build_llm_reviewer if self.llm_config else None,
            min_cases=settings.eval_min_cases,
            max_cases=settings.eval_max_cases,
            min_improvement=settings.eval_min_improvement,
            min_holdout_cases=settings.eval_min_holdout_cases,
            max_metric_regression=settings.eval_max_metric_regression,
            candidate_generator=(
                RootCauseEvolutionGenerator(self.chat_client)
                if self.chat_client else None
            ),
        )
        self.skill_evolution = SkillEvolutionEngine(
            self.store,
            reviewer_factory=(lambda artifact: AgentSkillReplayReviewer(
                    artifact, self.chat_client,
                    settings.agent_token_budget,
                    settings.agent_time_budget_seconds,
                )) if self.chat_client else None,
            min_cases=settings.eval_min_cases,
            max_cases=settings.eval_max_cases,
            min_improvement=settings.eval_min_improvement,
            min_holdout_cases=settings.eval_min_holdout_cases,
            max_metric_regression=settings.eval_max_metric_regression,
        )
        self.publisher = PublicationWorker(
            self.store, lambda installation: self.github_client_for_installation(installation),
            lease_seconds=settings.queue_lease_seconds, max_attempts=settings.queue_max_attempts,
        )
        self.queue = TaskQueue(
            self._process_queued, settings.async_workers, settings.redis_url,
            settings.queue_max_attempts, settings.queue_lease_seconds,
            self._on_dead_letter,
        )

    def close(self) -> None:
        """Drain task and publication workers before releasing pooled storage."""
        self.queue.close(wait=True)
        self.publisher.close(wait=True)
        close_store = getattr(self.store, "close", None)
        if close_store:
            close_store()

    def _build_llm_reviewer(self, prompt: str = "") -> OpenAICompatibleReviewer:
        if not self.llm_config:
            raise RuntimeError("no LLM provider is configured")
        return OpenAICompatibleReviewer(
            str(self.llm_config["base_url"]),
            str(self.llm_config["api_key"]),
            str(self.llm_config["model"]),
            self.settings.timeout_seconds,
            system_prompt=prompt,
            provider=str(self.llm_config["provider"]),
            extra_headers=dict(self.llm_config.get("headers") or {}),
        )

    def _build_agentic_reviewer(self) -> AgenticReviewer | ContractReviewer:
        if self.settings.contract_review:
            return ContractReviewer(self.settings, self.chat_client, self.store)
        enabled = {
            item.strip() for item in self.settings.enabled_agents.split(",") if item.strip()
        }
        unknown = enabled.difference({
            "lead", "security", "correctness-reliability", "critic"
        })
        if unknown:
            raise ValueError("unsupported enabled Agent role(s): %s" % ", ".join(sorted(unknown)))
        active_prompt = self.store.get_active_skill_version("llm-review")
        structured_config = {}
        if active_prompt:
            run = next((
                item for item in self.store.list_evolution_runs(200)
                if int(item.get("candidate_version") or 0) == int(active_prompt["version"])
                and (item.get("metrics") or {}).get("structured_candidate")
            ), None)
            if run:
                structured_config = (
                    run["metrics"]["structured_candidate"].get("candidate") or {}
                )
        return AgenticReviewer(
            self.store, self.chat_client,
            self.settings.agent_token_budget,
            self.settings.agent_time_budget_seconds,
            self.settings.llm_input_cost_per_million,
            self.settings.llm_output_cost_per_million,
            enabled,
            [
                item for item in self.registry.reviewers()
                if not isinstance(item, OpenAICompatibleReviewer)
            ],
            None,
            self.settings.repair_test_command,
            active_prompt["prompt"] if active_prompt else "",
            structured_config,
            self.memory,
            self.context_manager,
            self._active_agent_skills,
            configuration_id=review_profile(
                self.settings, self.chat_client, "agentic", AgenticReviewer.name, rules=self.registry.list(),
            )["profile"],
        )

    def reload_skills(self) -> list:
        if self.llm_config:
            active = self.store.get_active_skill_version("llm-review")
            self.registry.register(
                "llm-review",
                self._build_llm_reviewer(active["prompt"] if active else ""),
                "1.0.0", "Context-aware AI code review via %s" % self.llm_config["provider"],
            )
        self.registry.reload()
        skills = self.registry.list()
        self.reviewer = self._build_agentic_reviewer()
        self.harness = ReviewHarness(
            self.store, self.reviewer, self.settings.max_steps, self.settings.timeout_seconds,
            observability=self.observability, profile_provider=self._review_profile,
        )
        return skills

    def _active_agent_skills(self, tenant_id: str) -> list:
        values = {skill.name: skill for skill in self.registry.agent_skills()}
        for version in self.store.list_active_skill_artifacts(tenant_id):
            artifact = validate_artifact(version["artifact"], version["skill_name"])
            values[version["skill_name"]] = AgentSkill.from_artifact(
                artifact, str(version["version"])
            )
        return [values[name] for name in sorted(values)]

    def list_skills(self, tenant_id: str) -> list:
        scanners = [item for item in self.registry.list() if item.get("kind") == "scanner"]
        return scanners + [{
            "name": skill.name, "version": skill.version,
            "description": skill.description, "source": skill.source,
            "kind": "agent-skill", "sandboxed": False,
            "permissions": list(skill.allowed_tools),
            "content_sha256": skill.content_sha256,
            "resources": list(skill.resource_paths),
        } for skill in self._active_agent_skills(tenant_id)]

    def _validate_review(self, repository: str, diff: str) -> None:
        if not repository or len(repository) > 250:
            raise ValueError("repository is required and must be at most 250 characters")
        size = len(diff.encode("utf-8"))
        if size == 0:
            raise ValueError("diff is required")
        if size > self.settings.max_diff_bytes:
            raise ValueError("diff exceeds maximum size of %d bytes" % self.settings.max_diff_bytes)

    def _require_agentic_model(self) -> None:
        if self.chat_client is None:
            raise RuntimeError("agentic review requires a configured model")

    def _create_task(
        self, repository: str, diff: str, pull_request: int | None, *, source: str,
        tenant_id: str, mode: str, repository_root: str, enabled_agents: list | None,
        enabled_skills: list | None, base_sha: str | None, head_sha: str | None,
        github_issue_url: str = "", installation_id: int | None = None,
    ) -> str:
        self._validate_review(repository, diff)
        RunMode.parse(mode)
        self._require_agentic_model()
        if self.settings.contract_review:
            if enabled_agents or enabled_skills:
                raise ValueError("contract review does not accept enabled_agents or enabled_skills")
            # Only an operator-bound checkout is eligible for this reviewer.
            repository_root = ""
        else:
            self._validate_repository_root(repository_root)
        self._validate_enabled_agents(enabled_agents)
        self._validate_enabled_skills(enabled_skills, tenant_id)
        self._authorize_repository(tenant_id, repository)

        revisions = {}
        if base_sha is not None or head_sha is not None:
            base, head = normalize_sha(base_sha), normalize_sha(head_sha)
            if base is None or head is None:
                raise ValueError("base_sha and head_sha must both be 40-character hex SHAs")
            revisions = {"base_sha": base, "head_sha": head}
        task_id = str(uuid.uuid4())
        self._persist_review_task(task_id, repository, pull_request, tenant_id, source, {
            **_diff_metadata(diff),
            "repository_root": repository_root,
            "enabled_agents": enabled_agents or [],
            "enabled_skills": enabled_skills or [],
            "github_issue_url": github_issue_url,
            "installation_id": installation_id,
            **revisions,
        }, diff=diff)
        return task_id

    def _review_profile(self, tenant_id, repository, options, diff=None):
        rules = ()
        if isinstance(self.reviewer, ContractReviewer):
            root = self.reviewer.checkout_root(tenant_id, repository)
            mode = "checkout" if root else "patch"
            revision = options.get("github_revision") or (None, None)
            if root and (diff is not None or revision[1]):
                reason = _checkout_reason(root, options.get("base_sha") or revision[0],
                                          options.get("head_sha") or revision[1], diff)
                mode = "patch" if reason else "checkout"
        else:
            mode = "checkout" if os.path.isdir(options.get("repository_root") or repository) else "patch"
            rules = (self.list_skills(tenant_id), getattr(self.reviewer, "prompt_overlay", ""),
                     options.get("enabled_agents"), options.get("enabled_skills"))
        return review_profile(self.settings, self.chat_client, mode, self.reviewer.name, rules=rules)

    def _create_deferred_task(
        self, repository: str, pull_request: Optional[int], source: str,
        tenant_id: str, payload: Dict[str, Any], *, revision=None,
    ) -> tuple[str, bool]:
        profile = self._review_profile(tenant_id, repository, payload)["profile"]
        task_id = (
            revision_task_id(tenant_id, repository, pull_request, revision, profile=profile)
            if revision else str(uuid.uuid4())
        )
        created = self._persist_review_task(
            task_id, repository, pull_request, tenant_id, source,
            {**payload, "diff_pending": True, "review_profile": profile},
            revision=(*revision, profile) if revision else None,
        )
        return task_id, created

    def _persist_review_task(
        self, task_id: str, repository: str, pull_request: int | None, tenant_id: str,
        source: str, options: dict, *, diff: str | None = None, revision=None,
    ) -> bool:
        assignment = (
            {"lane": "not-applicable", "shadow": False} if self.settings.contract_review
            else self.releases.assignment(tenant_id, "llm-review", task_id)
        )
        return self.store.create(task_id, repository, pull_request, {
            **options,
            "source": source,
            "release_lane": assignment["lane"], "shadow": assignment["shadow"],
            "mode": RunMode.AGENTIC.value,
        }, tenant_id, revision=revision, diff=diff)

    def create_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", tenant_id: str = "default", mode: str = "",
        repository_root: str = "", enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
        base_sha: Optional[str] = None, head_sha: Optional[str] = None,
    ) -> Dict[str, Any]:
        task_id = self._create_task(
            repository, diff, pull_request, source=source, tenant_id=tenant_id, mode=mode,
            repository_root=repository_root, enabled_agents=enabled_agents, enabled_skills=enabled_skills,
            base_sha=base_sha, head_sha=head_sha,
        )
        task = self.store.get(task_id, tenant_id)
        report = self._execute_review(task, diff, span_name="review")
        return {"task_id": task_id, "state": "SUCCESS", "report": report.to_dict()}

    def enqueue_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", github_issue_url: str = "", installation_id: Optional[int] = None,
        tenant_id: str = "default", mode: str = "", repository_root: str = "",
        enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
        base_sha: Optional[str] = None, head_sha: Optional[str] = None,
    ) -> Dict[str, Any]:
        task_id = self._create_task(
            repository, diff, pull_request, source=source, tenant_id=tenant_id, mode=mode,
            repository_root=repository_root, enabled_agents=enabled_agents, enabled_skills=enabled_skills,
            base_sha=base_sha, head_sha=head_sha,
            github_issue_url=github_issue_url, installation_id=installation_id,
        )
        self._enqueue_task(task_id, tenant_id, initial=True)
        return {"task_id": task_id, "state": "PENDING", "queue": self.queue.backend}

    def _enqueue_task(self, task_id: str, tenant_id: str, *, initial: bool = False) -> None:
        try:
            self.queue.submit({"task_id": task_id, "tenant_id": tenant_id}, message_id=task_id)
        except Exception:
            if initial:
                error = "Could not enqueue review"
                self.store.fail(
                    task_id, error, TraceEvent(1, TaskState.FAILED, error, utc_now()), pending_only=True,
                )
            raise
        metrics.inc("reviews_enqueued_total")

    def _process_queued(self, payload: Dict[str, Any]) -> None:
        task_id = payload["task_id"]
        task = self.store.get(task_id, payload.get("tenant_id"))
        if task is None:
            raise PermanentTaskError("task record no longer exists")
        if task["state"] == TaskState.SUCCESS.value:
            return

        options = task["input"]
        # Older producers stored these options in the queued message.
        if options.get("github_revision"):
            profile = self._review_profile(task["tenant_id"], task["repository"], options)
            if profile["profile"] != options.get("review_profile"):
                raise PermanentTaskError("Review configuration changed. Request a fresh GitHub review.")
        diff_url = options.get("diff_url", payload.get("diff_url"))
        issue_url = options.get("github_issue_url", payload.get("github_issue_url"))
        installation_id = options.get("installation_id", payload.get("installation_id"))
        diff = self.store.get_task_payload(task_id)
        if diff is None and diff_url:
            diff = self._capture_review_diff(task, diff_url, installation_id)
        if diff is None:
            raise PermanentTaskError("task payload no longer exists")

        publication = None
        if self.settings.auto_post_review and issue_url and task["pull_request"]:
            publication = {"installation_id": installation_id}
        self._execute_review(task, diff, span_name="review.async", publication=publication)

    def _execute_review(
        self, task: dict, diff: str, *, span_name: str, publication=None,
    ) -> ReviewReport:
        task_id, tenant_id = task["id"], task["tenant_id"]
        repository, pull_request = task["repository"], task["pull_request"]
        options = task["input"]
        finding_head = None
        # Deferred GitHub reviews can see only a delta and cannot resolve absent findings.
        if pull_request is not None and "diff_pending" not in options:
            finding_head = options.get("head_sha") or options.get("diff_sha256")

        try:
            with self.observability.span(
                span_name, task_id, task_id=task_id, tenant_id=tenant_id, repository=repository,
            ), metrics.timer("review_duration"):
                report = self.harness.run(
                    task_id, repository, pull_request, diff, tenant_id,
                    publication=publication, finding_head=finding_head,
                )
        except Exception:
            metrics.inc("reviews_failed_total")
            self._observe_review(task, failed=True)
            raise
        metrics.inc("reviews_total")
        self._observe_review(task, failed=False)
        return report

    def _observe_review(self, task: dict, *, failed: bool) -> None:
        tenant_id = task["tenant_id"]
        lane = task["input"].get("release_lane", "stable")
        try:
            if not self.settings.contract_review and lane != "not-applicable":
                self.releases.observe(tenant_id, "llm-review", failed, lane)
            if failed:
                self.alerts.evaluate(tenant_id)
        except Exception:
            log.exception("Could not record the rollout outcome for review %s", task["id"])

    def pending_verification(self, task_id: str, tenant_id: str):
        """Read private, tenant-scoped verification notes separately from published reports."""
        task = self.store.get(task_id, tenant_id)
        if not task or task["state"] != TaskState.SUCCESS.value:
            return None
        entry = self.store.load_checkpoints(task_id).get("contract-verification", {})
        return entry.get("state", {}).get("items", [])

    def _capture_review_diff(self, task, diff_url, installation_id):
        task_id, tenant_id = task["id"], task["tenant_id"]
        repository, number = task["repository"], task["pull_request"]
        client = self.github_client_for_installation(installation_id)
        client.ensure_repository_access(repository)
        revision = task["input"].get("github_revision")
        updates = {"diff_pending": False}
        if revision:
            revision = tuple(revision)
            anchor = self.store.review_revisions.previous_head(
                tenant_id, repository, number, revision, profile=task["input"]["review_profile"],
            )
            try:
                diff, scope = select_diff(
                    client, repository, number, revision, anchor, self.settings.max_diff_bytes,
                    before=task["input"].get("github_before_sha"),
                )
                if scope["mode"] == "incremental":
                    options = dict(task["input"], base_sha=scope["anchor_sha"])
                    if self._review_profile(tenant_id, repository, options, diff)["profile"] != options["review_profile"]:
                        diff, scope = select_diff(
                            client, repository, number, revision, None, self.settings.max_diff_bytes,
                        )
            except StalePullRequest as exc:
                raise PermanentTaskError(str(exc)) from exc
            updates.update(review_scope=scope, base_sha=scope["anchor_sha"], head_sha=revision[1])
        else:
            diff = client.fetch_diff(diff_url)
        if diff or not revision:
            self._validate_review(repository, diff)
        updates.update(_diff_metadata(diff))
        self.store.save_task_payload(task_id, diff, input_updates=updates)
        return self.store.get_task_payload(task_id)

    def _on_dead_letter(self, payload: Dict[str, Any], error: str) -> None:
        task_id = payload.get("task_id", "")
        tenant_id = payload.get("tenant_id", "default")
        task = self.store.get(task_id, tenant_id) if task_id else None
        if task and task.get("state") not in {
            TaskState.SUCCESS.value, TaskState.FAILED.value, TaskState.CANCELLED.value,
        }:
            step = max(
                [int(item.get("step", 0)) for item in task.get("trace", [])] or [0]
            ) + 1
            self.store.fail(
                task_id, error,
                TraceEvent(
                    step, TaskState.FAILED,
                    "Task entered the dead-letter queue: %s" % error, utc_now(),
                ),
            )
        self.store.create_alert(
            tenant_id, "dlq:%s" % (task_id or "unknown"), "critical",
            "Task %s entered the dead-letter queue: %s" % (task_id, error),
        )
        metrics.inc("dead_letters_total")

    def handle_github_pull_request(
        self, payload: Dict[str, Any], delivery_id: str,
        payload_sha256: str, tenant_id: str = "",
    ) -> Dict[str, Any]:
        installation_id = (payload.get("installation") or {}).get("id")
        tenant_id = tenant_id or (
            self.store.installation_tenant(installation_id) if installation_id else None
        ) or self.settings.default_tenant_id
        if not self.store.claim_webhook(
            delivery_id, tenant_id, "pull_request", payload_sha256
        ):
            existing = self.store.get_webhook(delivery_id) or {}
            task_id = existing.get("task_id") if existing.get("tenant_id") == tenant_id else None
            task = self.store.get(task_id, tenant_id) if task_id else None
            return {"duplicate": True, "task_id": task_id, "state": task["state"] if task else "ACCEPTED"}
        action = payload.get("action")
        if action not in {"opened", "reopened", "synchronize"}:
            self.store.complete_webhook(delivery_id, None)
            return {"ignored": True, "reason": "unsupported pull_request action: %s" % action}
        self._require_agentic_model()
        pull = payload.get("pull_request") or {}
        repository = (payload.get("repository") or {}).get("full_name", "")
        number = payload.get("number")
        diff_url = pull.get("diff_url")
        if (not isinstance(repository, str) or len(repository) > 250
                or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII)
                or any(part in {".", ".."} for part in repository.split("/"))
                or type(number) is not int or number < 1 or not diff_url):
            raise ValueError("invalid GitHub pull_request payload")
        self._authorize_repository(tenant_id, repository)
        revision = pull_revision(pull)
        github = {
            "diff_url": diff_url, "github_issue_url": pull.get("issue_url", ""),
            "installation_id": installation_id,
        }
        task_id, created = self._create_deferred_task(
            repository, number, "github-webhook", tenant_id,
            {**github, "github_revision": list(revision) if revision else None,
             "github_before_sha": normalize_sha(payload.get("before"))},
            revision=revision,
        )
        if created:
            self._enqueue_task(task_id, tenant_id, initial=True)
        self.store.complete_webhook(delivery_id, task_id)
        result = {"task_id": task_id, "state": self.store.get(task_id, tenant_id)["state"],
                  "queue": self.queue.backend, "reused": not created}
        result["will_post_to_github"] = self.settings.auto_post_review
        return result

    def github_client_for_installation(self, installation_id: Optional[int] = None) -> GitHubClient:
        if installation_id is None:
            return self.github
        if not self.settings.github_app_id or not self.settings.github_private_key_path:
            raise ValueError("GitHub App credentials are not configured")
        token = GitHubAppAuthenticator(
            self.settings.github_app_id, self.settings.github_private_key_path
        ).installation_token(installation_id)
        return GitHubClient(token)

    def create_fix(
        self, task_id: str, installation_id: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task or not task.get("report"):
            raise ValueError("completed task not found")
        if task.get("pull_request") is None:
            raise ValueError("fix commits require a GitHub pull request task")
        actual_tenant = task.get("tenant_id") or tenant_id or "default"
        if not self.store.repository_allowed(actual_tenant, task["repository"], True):
            raise PermissionError("automatic repair is not enabled for this repository")
        result = self.fixer.create_fix_commits(
            self.github_client_for_installation(installation_id),
            task["repository"], task["pull_request"], task["report"],
        )
        metrics.inc("fix_runs_total")
        return result

    def record_feedback(
        self, task_id: str, category: str, finding: Optional[dict], note: str,
        tenant_id: Optional[str] = None,
    ) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        if task.get("state") != "SUCCESS" or not task.get("report"):
            raise ValueError("feedback requires a completed review task")
        if category not in {"false_positive", "missed_issue", "bad_fix", "accepted"}:
            raise ValueError("unsupported feedback category")
        self.store.record_failure_case(task_id, category, {"finding": finding, "note": note[:2000]})
        self.memory.remember_feedback(
            task.get("tenant_id") or tenant_id or "default", task["repository"],
            task_id, category, finding, note[:2000],
        )
        metrics.inc("feedback_total")
        return {"recorded": True, "category": category}

    def resume_task(self, task_id: str, tenant_id: Optional[str] = None) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        if task["state"] == "SUCCESS":
            return {"task_id": task_id, "state": "SUCCESS", "report": task["report"]}
        if not task["input"].get("diff_url") and self.store.get_task_payload(task_id) is None:
            raise ValueError("task payload is no longer available")
        self._enqueue_task(task_id, task["tenant_id"])
        return {"task_id": task_id, "state": "PENDING", "resumed": True}

    def cancel_task(self, task_id: str, tenant_id: Optional[str] = None) -> bool:
        return self.store.request_cancel(task_id, tenant_id)

    def _authorize_repository(self, tenant_id: str, repository: str) -> None:
        if not self.store.repository_allowed(tenant_id, repository):
            raise PermissionError("repository is not authorized for this tenant")

    @staticmethod
    def _validate_repository_root(repository_root: str) -> None:
        if not repository_root:
            return
        import os
        if not os.path.isabs(repository_root) or not os.path.isdir(repository_root):
            raise ValueError("repository_root must be an existing absolute directory")

    @staticmethod
    def _validate_enabled_agents(enabled_agents: Optional[list]) -> None:
        if enabled_agents is None:
            return
        allowed = {"lead", "security", "correctness-reliability", "critic"}
        unknown = set(enabled_agents).difference(allowed)
        if unknown:
            raise ValueError("unsupported enabled Agent role(s): %s" % ", ".join(sorted(unknown)))

    def _validate_enabled_skills(
        self, enabled_skills: Optional[list], tenant_id: str,
    ) -> None:
        if enabled_skills is None:
            return
        if not all(isinstance(item, str) for item in enabled_skills):
            raise ValueError("enabled_skills must contain Agent Skill names")
        available = {skill.name for skill in self._active_agent_skills(tenant_id)}
        unknown = set(enabled_skills).difference(available)
        if unknown:
            raise ValueError(
                "unknown enabled Agent Skill(s): %s" % ", ".join(sorted(unknown))
            )
