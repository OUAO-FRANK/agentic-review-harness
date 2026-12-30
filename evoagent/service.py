from contextlib import nullcontext
from copy import copy
import hashlib
import logging
import time
import uuid
from typing import Any, Dict, Optional

from .access import valid_installation, valid_repository
from .agentic_core import AgenticReviewer
from .auth import AuthManager
from .config import Settings
from .context_manager import ContextManager
from .dispatch import Dispatcher, INLINE_GENERATION, ObsoleteExecution
from .evolution import EvolutionEngine
from .evolution_v2 import RootCauseEvolutionGenerator
from .repairs import approve_fix, preview_fix
from .github import GitHubAppAuthenticator, GitHubClient
from .governance import export_metadata
from .github_updates import UpdateDelivery, accept_comment
from .harness import ReviewHarness
from .metrics import metrics
from .llm import JsonChatClient
from .modes import RunMode, resolve_mode
from .memory import MemoryManager
from .models import ReviewReport, TaskState, TraceEvent
from .observability import AlertManager, Observability
from .postgres_store import create_store
from .publication_outbox import PublicationWorker
from .review.coverage import inventory
from .review.incremental import StalePullRequest, normalize_sha, pull_revision, select_diff
from .review.policy import CAPACITY, Policies
from .review.diagnostics import import_sarif
from .review.workspace import Workspace
from .reviewer import (
    LocalRuleReviewer, OpenAICompatibleReviewer, ReliabilityRuleReviewer, SecurityRuleReviewer,
)
from .skills import AgentSkill, SkillRegistry
from .skill_evolution import AgentSkillReplayReviewer, SkillEvolutionEngine, validate_artifact
from .store import TaskStore, utc_now
from .task_queue import PermanentTaskError, TaskQueue
from .rollout import ReleaseManager
from .runtime import RuntimeCancelled


log = logging.getLogger(__name__)


def _diff_metadata(diff: str) -> dict:
    encoded = diff.encode("utf-8")
    return {"diff_bytes": len(encoded), "diff_sha256": hashlib.sha256(encoded).hexdigest()}


class ReviewConflict(ValueError):
    """A scoped request key is already bound to another or expired input."""


class ReviewService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.role = settings.process_role
        self.policies = Policies.load(settings.policy_file)
        self.llm_config = settings.review_configuration()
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
            JsonChatClient(
                str(self.llm_config["base_url"]), str(self.llm_config["api_key"]),
                str(self.llm_config["model"]), str(self.llm_config["provider"]),
                settings.timeout_seconds, dict(self.llm_config.get("headers") or {}),
            ) if self.llm_config else None
        )
        self.reviewer = self._build_agentic_reviewer()
        self.harness = ReviewHarness(
            self.store, self.reviewer, settings.max_steps, settings.timeout_seconds,
            observability=self.observability,
        )
        self.github = GitHubClient(settings.github_token)
        self.auth = AuthManager(
            self.store, settings.auth_secret, settings.session_ttl_seconds,
            settings.bootstrap_admin_username, settings.bootstrap_admin_password,
            settings.default_tenant_id,
        )
        self.releases = ReleaseManager(self.store, local_only=settings.review_engine == "local")
        self.alerts = AlertManager(
            self.store, settings.alert_failure_rate, settings.alert_min_samples, settings.alert_window_seconds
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
            may_publish=self._may_publish,
        )
        self.publisher.updates = UpdateDelivery(self)
        self.queue = TaskQueue(
            self._process_queued, settings.async_workers, settings.redis_url if self.role != 'publisher' else '',
            settings.queue_max_attempts, settings.queue_lease_seconds,
            self._on_dead_letter, start_workers=False,
        )
        self.dispatcher = Dispatcher(
            self.store.dispatch, self.queue, settings.queue_lease_seconds,
            tenant_limit=settings.tenant_concurrency, repository_limit=settings.repository_concurrency,
            per_minute=settings.tenant_reviews_per_minute, scoped=self.policies.scoped,
        )
        if self.role in ("all", "worker"):
            self.queue.start()

    def _may_publish(self, task):
        options = task["input"]
        if options.get("expired") or options.get("shadow_of"):
            return False
        tenant, repo = task["tenant_id"], task["repository"]
        policy = self.policies.resolve(tenant, repo)
        if not self.store.repository_allowed(tenant, repo) or not policy.rules.get("allow_comments", True):
            return False
        if not options.get("policy_version"):
            return not (policy.rules or policy.paths or policy.checkout)
        return options["policy_version"] == policy.version

    def start(self):
        if isinstance(self.store, TaskStore):
            self.store.start()
        if self.role in ("all", "worker"):
            self.dispatcher.start()
        if self.role in ("all", "publisher") and self.settings.auto_post_review:
            self.publisher.start(self.settings.async_workers)

    def readiness(self):
        checks = {"database": self.store.dispatch.probe}
        if self.role != "publisher":
            checks["queue"] = self.queue.probe
        failures = []
        for name, probe in checks.items():
            try:
                probe()
            except Exception:
                failures.append(name)
        return {"role": self.role, "ready": not failures, "unavailable": failures}

    def operations(self, tenant_id):
        window = self.settings.alert_window_seconds
        stats = self.store.dispatch.stats(tenant_id, window)
        usage = self.store.usage.window(tenant_id, time.time() - window)
        alerts = ["unavailable-" + key for key in self.readiness()["unavailable"]]
        if stats["oldest_queue_seconds"] > self.settings.queue_lease_seconds * 2:
            alerts.append("queue-delay")
        if stats["oldest_publication_seconds"] > self.settings.queue_lease_seconds * 2:
            alerts.append("publication-delay")
        if stats["failed_publications_window"]:
            alerts.append("publication-failure")
        if stats["uncertain_window"]:
            alerts.append("publication-uncertain")
        if (stats["tasks_total"] >= self.settings.alert_min_samples
                and stats["tasks_failed"] / max(stats["tasks_total"], 1) > self.settings.alert_failure_rate):
            alerts.append("review-failure-rate")
        return {**stats, "usage": usage, "active_alerts": alerts,
                "degraded_rate": usage["degraded"] / max(usage["completed"], 1)}

    def close(self) -> None:
        """Drain task and publication workers before releasing pooled storage."""
        if hasattr(self, 'dispatcher'):
            self.dispatcher.close()
        self.queue.close(wait=True)
        self.publisher.close(wait=True)
        if hasattr(self, 'observability'):
            self.observability.close()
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

    def _build_agentic_reviewer(self) -> AgenticReviewer | LocalRuleReviewer:
        if self.settings.review_engine == "local":
            return LocalRuleReviewer()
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
            observability=self.observability,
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
        if not isinstance(repository, str) or not repository.strip() or len(repository) > 250:
            raise ValueError("repository is required and must be at most 250 characters")
        if not isinstance(diff, str) or not diff.strip():
            raise ValueError("diff is required")
        size = len(diff.encode("utf-8"))
        if size > self.settings.max_diff_bytes:
            raise ValueError("diff exceeds maximum size of %d bytes" % self.settings.max_diff_bytes)
        # Recognizable partial patches still need a coverage report, including pure deletions.
        files = inventory(diff)
        if not files or any(not item.get("path") for item in files):
            raise ValueError("expected a unified diff with file headers")

    @staticmethod
    def _validate_pr(number):
        if type(number) is not int or not 0 < number < 2**31:
            raise ValueError("pull_request must be a positive 32-bit integer")

    def _require_agentic_model(self) -> None:
        if self.settings.review_engine == "agentic" and self.chat_client is None:
            raise RuntimeError("agentic review requires a configured model")

    def _create_task(
        self, repository: str, diff: str, pull_request: int | None, *, source: str,
        tenant_id: str, mode: str, repository_root: str, enabled_agents: list | None,
        enabled_skills: list | None, base_sha: str | None, head_sha: str | None,
        github_issue_url: str = "", installation_id: int | None = None, queued: bool = False, sarif=None,
        actor=None, inline_seconds=None, request_identity: tuple[str, str] | None = None,
    ) -> tuple[str, dict | None]:
        self._validate_review(repository, diff)
        if pull_request is not None:
            self._validate_pr(pull_request)
        if not isinstance(repository_root, str) or not isinstance(mode, str):
            raise ValueError("repository_root and mode must be strings")
        for name, selected in (("enabled_agents", enabled_agents), ("enabled_skills", enabled_skills)):
            if selected is not None and (not isinstance(selected, list) or not all(isinstance(v, str) for v in selected)):
                raise ValueError(f"{name} must be an array of names")
        if self.settings.review_engine == "local":
            if mode not in ("", "local") or enabled_skills or enabled_agents:
                raise ValueError("Local review does not use model roles or agent skills")
        else:
            RunMode.parse(mode)
        self._require_agentic_model()
        if repository_root and repository_root != self.policies.resolve(tenant_id, repository).checkout:
            raise ValueError("repository_root must be bound by operator policy")
        self._validate_enabled_agents(enabled_agents)
        self._validate_enabled_skills(enabled_skills, tenant_id)
        self._authorize_repository(tenant_id, repository)

        revisions = {}
        if base_sha is not None or head_sha is not None:
            base, head = normalize_sha(base_sha), normalize_sha(head_sha)
            if base is None or head is None:
                raise ValueError("base_sha and head_sha must both be 40-character hex SHAs")
            revisions = {"base_sha": base, "head_sha": head}
        if sarif is not None:
            revisions["diagnostics"] = import_sarif(sarif, head_sha, diff)
        task_id = request_identity[0] if request_identity else str(uuid.uuid4())
        created = self._persist_review_task(task_id, repository, pull_request, tenant_id, source, {
            **_diff_metadata(diff),
            **({"request_digest": request_identity[1]} if request_identity else {}),
            **({"requested_by": actor} if actor else {}),
            "repository_root": repository_root,
            "enabled_agents": enabled_agents or [],
            "enabled_skills": enabled_skills or [],
            "github_issue_url": github_issue_url,
            "installation_id": installation_id,
            **revisions,
        }, diff=diff, queued=queued, inline_seconds=inline_seconds)
        if created:
            return task_id, None
        # The unique task insert won elsewhere. Never dispatch again, even if
        # the winning process died before returning its HTTP response.
        task = self.store.get(task_id, tenant_id)
        if (not request_identity or not task or task["input"].get("expired")
                or task["input"].get("request_digest") != request_identity[1]):
            raise ReviewConflict("Idempotency-Key already used for a different or expired review")
        return task_id, {"task_id": task_id, "state": task["state"], "replayed": True}

    def _create_deferred_task(
        self, repository: str, pull_request: Optional[int], source: str,
        tenant_id: str, payload: Dict[str, Any], *, revision=None, delivery=None,
    ) -> tuple[str, bool]:
        task_id = (
            self.store.review_revisions.current_id(tenant_id, repository, pull_request, revision)
            if revision else str(uuid.uuid4())
        )
        created = self._persist_review_task(
            task_id, repository, pull_request, tenant_id, source,
            {**payload, "diff_pending": True}, revision=revision, queued=True, delivery=delivery,
        )
        return task_id, created

    def _persist_review_task(
        self, task_id: str, repository: str, pull_request: int | None, tenant_id: str,
        source: str, options: dict, *, diff: str | None = None, revision=None, queued=False, delivery=None,
        inline_seconds=None,
    ) -> bool:
        policy = self.policies.resolve(tenant_id, repository)
        assignment = self.releases.plan(tenant_id, task_id, policy, self.settings.review_engine,
                                        self.settings.review_profile, getattr(self.chat_client, "model", ""))
        return self.store.create(task_id, repository, pull_request, {
            **options,
            "source": source,
            "policy_version": policy.version,
            "capacity": {key: policy.rules[key] for key in CAPACITY & policy.rules.keys()},
            **assignment,
        }, tenant_id, revision=revision, diff=diff, queued=queued, delivery=delivery,
            inline_seconds=inline_seconds)

    def create_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", tenant_id: str = "default", mode: str = "",
        repository_root: str = "", enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
        base_sha: Optional[str] = None, head_sha: Optional[str] = None, sarif=None, actor=None,
        request_identity: tuple[str, str] | None = None,
    ) -> Dict[str, Any]:
        # A running server can reconcile an interrupted request. CLI and direct
        # callers do not run a dispatcher and must not leave work for a server.
        seconds = self.dispatcher.lease if self.dispatcher.thread is not None else None
        task_id, replay = self._create_task(
            repository, diff, pull_request, source=source, tenant_id=tenant_id, mode=mode,
            repository_root=repository_root, enabled_agents=enabled_agents, enabled_skills=enabled_skills,
            base_sha=base_sha, head_sha=head_sha, sarif=sarif, actor=actor, inline_seconds=seconds,
            request_identity=request_identity,
        )
        if replay:
            return replay
        job = {"task_id": task_id, "generation": INLINE_GENERATION}
        with self.dispatcher.running(job) if seconds is not None else nullcontext():
            task = self.store.get(task_id, tenant_id)
            report = self._execute_review(task, diff, span_name="review")
        return {"task_id": task_id, "state": "SUCCESS", "report": report.to_dict()}

    def enqueue_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", github_issue_url: str = "", installation_id: Optional[int] = None,
        tenant_id: str = "default", mode: str = "", repository_root: str = "",
        enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
        base_sha: Optional[str] = None, head_sha: Optional[str] = None, sarif=None, actor=None,
        request_identity: tuple[str, str] | None = None,
    ) -> Dict[str, Any]:
        task_id, replay = self._create_task(
            repository, diff, pull_request, source=source, tenant_id=tenant_id, mode=mode,
            repository_root=repository_root, enabled_agents=enabled_agents, enabled_skills=enabled_skills,
            base_sha=base_sha, head_sha=head_sha, sarif=sarif, actor=actor,
            github_issue_url=github_issue_url, installation_id=installation_id, queued=True,
            request_identity=request_identity,
        )
        if replay:
            return replay
        self._enqueue_task(task_id, tenant_id, initial=True)
        return {"task_id": task_id, "state": "PENDING", "queue": self.queue.backend}

    def _enqueue_task(self, task_id: str, tenant_id: str, *, initial: bool = False) -> None:
        try:
            if (initial and self.dispatcher.thread is not None
                    and self.queue.backend == "memory-acked" and any(self.dispatcher.limits.values())):
                # The intent is durable. Let one dispatcher choose the oldest eligible
                # job so arriving HTTP requests cannot keep taking the last slot.
                self.dispatcher.wake.set()
            elif self.store.dispatch.get(task_id):
                if not self.dispatcher.send(task_id, resume=not initial):
                    return
            else:
                # Tasks created before the delivery table was introduced.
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
        if task["state"] in (TaskState.SUCCESS.value, TaskState.CANCELLED.value):
            return

        if not self.store.dispatch.get(task_id):
            return self._run_queued(task, payload)
        job = self.store.dispatch.acquire(task_id, task["tenant_id"], self.settings.queue_lease_seconds,
                                          require_reservation=any(self.dispatcher.limits.values()),
                                          generation=payload.get("execution_generation"))
        if not job:
            return
        metrics.observe("queue_wait", max(0, job["started"] - job["created"]))
        try:
            with self.dispatcher.running(job):
                self._run_queued(task, payload)
        except ObsoleteExecution:
            return
        except Exception:
            if self.store.dispatch.abandon(job, self.settings.queue_lease_seconds):
                payload["execution_generation"] = job["generation"]
                raise

    def _run_queued(self, task: dict, payload: dict) -> None:
        task_id = task["id"]
        options = task["input"]
        # Older producers stored these options in the queued message.
        diff_url = options.get("diff_url", payload.get("diff_url"))
        issue_url = options.get("github_issue_url", payload.get("github_issue_url"))
        installation_id = options.get("installation_id", payload.get("installation_id"))
        diff = self.store.get_task_payload(task_id)
        if diff is None and diff_url:
            diff = self._capture_review_diff(task, diff_url, installation_id)
            task = self.store.get(task_id, task["tenant_id"])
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

        connections = self.store.review_session() if isinstance(self.store, TaskStore) else nullcontext()
        try:
            with connections, self.observability.span(
                span_name, task_id, task_id=task_id, tenant_id=tenant_id, repository=repository,
            ), metrics.timer("review_duration"):
                policy = self.policies.resolve(tenant_id, repository)
                if publication and policy.rules.get("allow_checks") and options.get("head_sha"):
                    publication["check_head"] = options["head_sha"]
                github = None
                if self.settings.github_context and options.get("github_revision") and not policy.checkout:
                    github = self.github_client_for_installation(options.get("installation_id"))
                workspace = Workspace.prepare(policy, diff, options, github=github,
                                              cancelled=lambda: self.store.is_cancelled(task_id),
                                              endpoint=self.llm_config.get("base_url", ""))
                if (workspace.fallback in {"unresolved-path", "malformed-diff", "source-mismatch"}
                        or any(row["scope"] != "review" for row in workspace.decisions.values())):
                    publication = None
                report = self._review_harness(options, policy).run(
                    task_id, repository, pull_request, diff, tenant_id,
                    publication=publication, finding_head=finding_head, workspace=workspace,
                )
        except (ObsoleteExecution, RuntimeCancelled):
            raise
        except Exception as exc:
            # Setup can fail before the harness has taken the first checkpoint.
            # Preserve an existing failure trace and never expose a provider payload.
            if self.store.get(task_id, tenant_id)["state"] == "PENDING":
                error = f"Review setup failed ({type(exc).__name__})"
                self.store.fail(task_id, error, TraceEvent(1, TaskState.FAILED, error, utc_now()),
                                pending_only=True)
            metrics.inc("reviews_failed_total")
            self._observe_review(task, failed=True)
            raise
        metrics.inc("reviews_total")
        self._observe_review(task, failed=False)
        return report

    def _review_harness(self, options, policy):
        model = options.get("release", {}).get("model")
        if model and "models" in policy.rules and model not in policy.rules["models"]:
            raise ValueError("configured model is not allowed by policy")
        if not model or (model == getattr(self.chat_client, "model", None) and not options.get("shadow_of")):
            return self.harness
        if not self.chat_client or (model != self.chat_client.model and model not in policy.rules.get("models", [])):
            raise ValueError("review model unavailable")
        reviewer = self._build_agentic_reviewer()
        reviewer.client = copy(self.chat_client)
        reviewer.client.model = model
        if options.get("shadow_of"):
            reviewer.memory_manager = None
        return ReviewHarness(self.store, reviewer, self.settings.max_steps, self.settings.timeout_seconds,
                             observability=self.observability)

    def _observe_review(self, task: dict, *, failed: bool) -> None:
        tenant_id = task["tenant_id"]
        try:
            self.releases.observe_task(task, failed)
            if failed:
                self.alerts.evaluate(tenant_id)
        except Exception:
            log.exception("Could not record the rollout outcome for review %s", task["id"])

    def _capture_review_diff(self, task, diff_url, installation_id):
        task_id, tenant_id = task["id"], task["tenant_id"]
        repository, number = task["repository"], task["pull_request"]
        client = self.github_client_for_installation(installation_id)
        client.ensure_repository_access(repository)
        revision = task["input"].get("github_revision")
        updates = {"diff_pending": False}
        if revision:
            revision = tuple(revision)
            anchor = (None if task["input"].get("recheck_of") else
                      self.store.review_revisions.previous_head(
                          tenant_id, repository, number, revision, task["input"],
                      ))
            try:
                diff, scope = select_diff(
                    client, repository, number, revision, anchor, self.settings.max_diff_bytes,
                    before=task["input"].get("github_before_sha"),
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
        if "execution_generation" in payload and not self.store.dispatch.dead(
            task_id, payload["execution_generation"], tenant_id
        ):
            return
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

    def handle_github_comment(self, payload, delivery_id, digest):
        return accept_comment(self, payload, delivery_id, digest)

    def request_recheck(self, task, revision, event_id):
        tenant, repo, number = task["tenant_id"], task["repository"], task["pull_request"]
        task_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "diffledger:recheck:" + event_id))
        if self.store.get(task_id, tenant):
            return task_id
        self._require_agentic_model()
        self._authorize_repository(tenant, repo)
        self._persist_review_task(task_id, repo, number, tenant, "review-reply", {
            "github_revision": list(revision), "recheck_of": task["id"], "diff_pending": True,
            "diff_url": f"https://api.github.com/repos/{repo}/pulls/{number}",
            "github_issue_url": f"https://api.github.com/repos/{repo}/issues/{number}",
            "installation_id": task["input"].get("installation_id"),
        }, queued=True)
        return task_id

    def github_route(self, payload, tenant_id=""):
        """Only repository webhooks without an App installation use the default tenant."""
        if "installation" not in payload:
            return tenant_id or self.settings.default_tenant_id, None
        installation = payload["installation"]
        if not isinstance(installation, dict) or not valid_installation(installation.get("id")):
            raise ValueError("invalid installation id")
        tenant = self.store.installation_tenant(installation["id"])
        if not tenant or (tenant_id and tenant_id != tenant):
            raise PermissionError("installation is not bound to this tenant")
        return tenant, installation["id"]

    def handle_github_pull_request(
        self, payload: Dict[str, Any], delivery_id: str,
        payload_sha256: str, tenant_id: str = "",
    ) -> Dict[str, Any]:
        tenant_id, installation_id = self.github_route(payload, tenant_id)
        previous = self.store.get_webhook(delivery_id)
        if (previous and previous["task_id"] and previous["tenant_id"] == tenant_id
                and previous["event_type"] == "pull_request" and previous["payload_sha256"] == payload_sha256):
            task = self.store.get(previous["task_id"], tenant_id)
            return {"duplicate": True, "task_id": previous["task_id"], "state": task["state"]}
        action = payload.get("action")
        if action not in {"opened", "reopened", "synchronize"}:
            self.store.claim_webhook(delivery_id, tenant_id, "pull_request", payload_sha256)
            return {"ignored": True, "reason": "unsupported pull_request action: %s" % action}
        self._require_agentic_model()
        pull = payload.get("pull_request") or {}
        repository = (payload.get("repository") or {}).get("full_name", "")
        number = payload.get("number")
        diff_url = pull.get("diff_url")
        if not valid_repository(repository) or not diff_url:
            raise ValueError("invalid GitHub pull_request payload")
        self._validate_pr(number)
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
            revision=revision, delivery=(delivery_id, payload_sha256),
        )
        if created:
            self._enqueue_task(task_id, tenant_id, initial=True)
        else:
            task_id = self.store.get_webhook(delivery_id)["task_id"]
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

    def create_fix(self, task_id, tenant, actor, finding_id, patch=None):
        return preview_fix(self, tenant, actor, task_id, finding_id, patch)

    def approve_fix(self, tenant, actor, key, digest, head_sha, reason):
        return approve_fix(self, tenant, actor, key, digest, head_sha, reason)

    def task_actions(self, principal, task):
        """UI hints only. Every operation still authorizes against current state on the server."""
        tenant, repo = task["tenant_id"], task["repository"]
        policy = self.policies.resolve(tenant, repo)
        options = task["input"]
        can_review = (principal.can("review") and not options.get("expired") and not options.get("shadow_of")
                      and self.store.repository_allowed(tenant, repo))
        report = task.get("report") or {}
        snapshot = report.get("execution", {}).get("snapshot", {})
        repairable = []
        if (can_review and task["state"] == "SUCCESS" and task["pull_request"] and principal.can("fix")
                and policy.rules.get("allow_repair") and policy.checkout and policy.version == options.get("policy_version")
                and snapshot.get("mode") == "git" and not snapshot.get("gaps")
                and self.store.repository_allowed(tenant, repo, True)):
            repairable = [f["gate"]["finding_id"] for f in report.get("findings", [])
                          if f.get("source") == "behavior" and f.get("gate", {}).get("passed")
                          and f["gate"].get("finding_id") and f["path"].endswith(".py")]
        return {
            "feedback": can_review and task["state"] == "SUCCESS" and bool(report),
            "resume": can_review and task["state"] == "FAILED",
            "cancel": can_review and task["state"] not in {"FAILED", "CANCELLED", "SUCCESS"},
            "export": principal.can("audit") and bool(policy.rules.get("allow_export"))
                      and self.store.repository_allowed(tenant, repo),
            "repairable": repairable,
        }

    def export_review(self, tenant, actor, task_id):
        task = self.store.get(task_id, tenant)
        if not task or not self.policies.resolve(tenant, task["repository"]).rules.get("allow_export"):
            raise PermissionError("review export is not available")
        self._authorize_repository(tenant, task["repository"])
        bundle = export_metadata(task)
        self.store.audit(tenant, actor, "review.export", task_id, {"format": "metadata-only"})
        return bundle

    def retention(self, tenant, actor, *, now=None, apply=False):
        return self.store.governance.run(tenant, actor, self.policies, now=now, apply=apply)

    def record_feedback(
        self, task_id: str, category: str, finding: Optional[dict], note: str,
        tenant_id: Optional[str] = None, *, actor="local", event_key=None,
    ) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        if task["input"].get("expired") or task["input"].get("shadow_of"):
            raise ValueError("expired and shadow reviews cannot receive feedback")
        if task.get("state") != "SUCCESS" or not task.get("report"):
            raise ValueError("feedback requires a completed review task")
        if category not in {"false_positive", "missed_issue", "bad_fix", "accepted", "fixed"}:
            raise ValueError("unsupported feedback category")
        self.store.inbox.submit(task, category, finding, note, actor, event_key=event_key)
        metrics.inc("feedback_total")
        return {"recorded": True, "category": category}

    def dead_letters(self, tenant_id, limit=100):
        rows = [item for item in self.queue.dead_letters(500)
                if (item.get("payload") or {}).get("tenant_id") == tenant_id]
        return rows[:max(1, min(limit, 500))]

    def replay_delivery(self, tenant_id, message_id):
        if not any(row["message_id"] == message_id for row in self.dead_letters(tenant_id, 500)):
            return False
        if not self.store.get(message_id, tenant_id):
            return False
        if self.store.dispatch.get(message_id):
            return self.dispatcher.send(message_id, resume="dead")
        return self.queue.replay_dead_letter(message_id)

    def mode_info(self):
        if self.settings.review_engine == "local":
            return {"requested": "local", "effective": "local", "model_configured": False}
        return resolve_mode(None, bool(self.llm_config)).to_dict()

    def resume_task(self, task_id: str, tenant_id: Optional[str] = None) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        if task["input"].get("expired"):
            raise ValueError("review expired, request a new review")
        if task["state"] == "SUCCESS":
            return {"task_id": task_id, "state": "SUCCESS", "report": task["report"]}
        if task["state"] == "CANCELLED" or task.get("cancel_requested"):
            raise ValueError("review cancelled, request a new review")
        if not task["input"].get("diff_url") and self.store.get_task_payload(task_id) is None:
            raise ValueError("task payload is no longer available")
        self._enqueue_task(task_id, task["tenant_id"])
        return {"task_id": task_id, "state": "PENDING", "resumed": True}

    def cancel_task(self, task_id: str, tenant_id: Optional[str] = None) -> bool:
        cancelled = self.store.request_cancel(task_id, tenant_id)
        if cancelled and self.dispatcher.thread is not None:
            self.dispatcher.wake.set()
        return cancelled

    def _authorize_repository(self, tenant_id: str, repository: str) -> None:
        if not self.store.repository_allowed(tenant_id, repository):
            raise PermissionError("repository is not authorized for this tenant")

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
        available = {skill.name for skill in self._active_agent_skills(tenant_id)}
        unknown = set(enabled_skills).difference(available)
        if unknown:
            raise ValueError(
                "unknown enabled Agent Skill(s): %s" % ", ".join(sorted(unknown))
            )
