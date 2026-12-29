import math
import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, Mapping, Optional

from diffledger.resources import resource_directory


_DOTENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def load_dotenv(paths: Optional[Iterable[str]] = None, *, target=None) -> None:
    """Load local dotenv files without overriding real process environment values.

    The project-root file has priority over ``evoagent/.env``.  This allows the
    latter to remain compatible with existing local setups while keeping the
    conventional root-level ``.env`` as the recommended location.
    """
    target = os.environ if target is None else target
    package_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(package_dir)
    candidates = list(paths) if paths is not None else [
        os.path.join(project_root, ".env"),
        os.path.join(package_dir, ".env"),
    ]
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                lines = handle.readlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                continue
            key, value = (part.strip() for part in line.split("=", 1))
            if not _DOTENV_KEY.fullmatch(key):
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            target.setdefault(key, value)


def _provider(name, base_url, api_key, model):
    provider = name.strip().lower()
    if provider in {"", "local", "none"}:
        return "custom" if base_url or api_key or model else "local"
    return provider


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    db_path: str
    max_diff_bytes: int
    max_steps: int
    timeout_seconds: int
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    github_webhook_secret: str
    github_token: str
    auto_post_review: bool
    database_url: str = ""
    redis_url: str = ""
    async_workers: int = 2
    memory_enabled: bool = True
    memory_recall_limit: int = 6
    memory_working_ttl_seconds: int = 86400
    skills_dir: str = "skills"
    github_app_id: str = ""
    github_app_slug: str = ""
    github_private_key_path: str = ""
    public_base_url: str = "http://127.0.0.1:8080"
    llm_provider: str = "local"
    deepseek_api_key: str = ""
    openrouter_api_key: str = ""
    openrouter_site_url: str = ""
    openrouter_app_name: str = "DiffLedger"
    eval_max_cases: int = 5
    eval_min_cases: int = 3
    eval_min_improvement: float = 0.01
    eval_min_holdout_cases: int = 2
    eval_max_metric_regression: float = 0.0
    auth_required: bool = False
    auth_secret: str = ""
    bootstrap_admin_username: str = ""
    bootstrap_admin_password: str = ""
    default_tenant_id: str = "default"
    session_ttl_seconds: int = 3600
    webhook_max_age_seconds: int = 600
    queue_max_attempts: int = 3
    queue_lease_seconds: int = 60
    tenant_concurrency: int = 0
    repository_concurrency: int = 0
    tenant_reviews_per_minute: int = 0
    process_role: str = 'all'
    review_engine: str = "agentic"
    review_profile: str = "classic"
    policy_file: str = ""
    github_context: bool = False
    repair_test_command: str = ""
    repair_verify_timeout_seconds: int = 120
    otel_endpoint: str = ""
    otel_service_name: str = "diffledger"
    alert_failure_rate: float = 0.20
    alert_min_samples: int = 10
    alert_window_seconds: int = 900
    alert_webhook_url: str = ""
    alert_smtp_host: str = ""
    alert_email_to: str = ""
    continuous_eval_seconds: int = 0
    agent_token_budget: int = 8000
    agent_time_budget_seconds: int = 60
    agent_context_window_tokens: int = 32768
    agent_context_input_tokens: int = 20000
    context_diff_token_budget: int = 12000
    context_observation_token_budget: int = 4000
    context_recent_observations: int = 2
    context_map_chunk_tokens: int = 3000
    enabled_agents: str = "lead,security,correctness-reliability,critic"
    llm_input_cost_per_million: float = 0.0
    llm_output_cost_per_million: float = 0.0
    evaluation_min_public_prs: int = 300
    evaluation_min_f1_improvement: float = 0.03
    evaluation_min_high_risk_improvement: float = 0.05

    def resolved_llm(self) -> Dict[str, object]:
        """Resolve a named provider to the existing OpenAI-compatible transport."""
        provider = _provider(self.llm_provider, self.llm_base_url, self.llm_api_key, self.llm_model)
        if provider == "local":
            return {}

        if provider == "deepseek":
            api_key = self.deepseek_api_key or self.llm_api_key
            if not api_key:
                raise ValueError("DeepSeek requires EVOAGENT_DEEPSEEK_API_KEY")
            return {
                "provider": "deepseek",
                "base_url": self.llm_base_url or "https://api.deepseek.com",
                "api_key": api_key,
                "model": self.llm_model or "deepseek-v4-flash",
                "headers": {},
            }

        if provider in {"openrouter-deepseek-free", "openrouter_deepseek_free"}:
            api_key = self.openrouter_api_key or self.llm_api_key
            if not api_key:
                raise ValueError("OpenRouter requires EVOAGENT_OPENROUTER_API_KEY")
            headers = {}
            if self.openrouter_site_url:
                headers["HTTP-Referer"] = self.openrouter_site_url
            if self.openrouter_app_name:
                headers["X-Title"] = self.openrouter_app_name
            return {
                "provider": "openrouter-deepseek-free",
                "base_url": self.llm_base_url or "https://openrouter.ai/api/v1",
                "api_key": api_key,
                "model": self.llm_model or "deepseek/deepseek-chat-v3-0324:free",
                "headers": headers,
            }

        if provider == "openrouter-free":
            api_key = self.openrouter_api_key or self.llm_api_key
            if not api_key:
                raise ValueError("OpenRouter requires EVOAGENT_OPENROUTER_API_KEY")
            headers = {}
            if self.openrouter_site_url:
                headers["HTTP-Referer"] = self.openrouter_site_url
            if self.openrouter_app_name:
                headers["X-Title"] = self.openrouter_app_name
            return {
                "provider": "openrouter-free",
                "base_url": self.llm_base_url or "https://openrouter.ai/api/v1",
                "api_key": api_key,
                "model": self.llm_model or "openrouter/free",
                "headers": headers,
            }

        if provider == "custom":
            if not (self.llm_base_url and self.llm_api_key and self.llm_model):
                raise ValueError(
                    "Custom LLM requires EVOAGENT_LLM_BASE_URL, "
                    "EVOAGENT_LLM_API_KEY and EVOAGENT_LLM_MODEL"
                )
            return {
                "provider": "custom",
                "base_url": self.llm_base_url,
                "api_key": self.llm_api_key,
                "model": self.llm_model,
                "headers": {},
            }
        raise ValueError("unsupported EVOAGENT_LLM_PROVIDER: %s" % self.llm_provider)

    def review_configuration(self) -> Dict[str, object]:
        """Check the same deployment assumptions at startup and in doctor."""
        self.validate_evolution()
        if self.process_role not in ("all", "api", "worker", "publisher"):
            raise ValueError("Invalid process role")
        if self.process_role in ("api", "worker") and not self.redis_url:
            raise ValueError("Split review roles require a shared Redis queue")
        if self.process_role == "publisher" and not self.auto_post_review:
            raise ValueError("Publisher role requires auto_post_review")
        if self.review_profile not in ("classic", "evidence"):
            raise ValueError("Unknown review profile")
        if self.review_engine not in ("agentic", "local"):
            raise ValueError("Unknown review engine")
        return self.resolved_llm() if self.review_engine == "agentic" else {}

    def validate_evolution(self) -> None:
        if self.eval_min_cases > self.eval_max_cases:
            raise ValueError("EVOAGENT_EVAL_MIN_CASES cannot exceed EVOAGENT_EVAL_MAX_CASES")
        if not 0.0 <= self.eval_min_improvement <= 1.0:
            raise ValueError("EVOAGENT_EVAL_MIN_IMPROVEMENT must be between 0 and 1")
        if self.eval_min_holdout_cases > self.eval_max_cases:
            raise ValueError("EVOAGENT_EVAL_MIN_HOLDOUT_CASES cannot exceed EVOAGENT_EVAL_MAX_CASES")
        if not 0.0 <= self.eval_max_metric_regression <= 1.0:
            raise ValueError("EVOAGENT_EVAL_MAX_METRIC_REGRESSION must be between 0 and 1")
        if self.auth_required and len(self.auth_secret.encode("utf-8")) < 32:
            raise ValueError(
                "EVOAGENT_AUTH_SECRET must contain at least 32 bytes when authentication is enabled"
            )
        if bool(self.bootstrap_admin_username) != bool(self.bootstrap_admin_password):
            raise ValueError("bootstrap admin username and password must be configured together")
        if not 0.0 <= self.alert_failure_rate <= 1.0:
            raise ValueError("EVOAGENT_ALERT_FAILURE_RATE must be between 0 and 1")
        prices = self.llm_input_cost_per_million, self.llm_output_cost_per_million
        if not all(math.isfinite(price) and price >= 0 for price in prices):
            raise ValueError("LLM token prices must be finite and non-negative")
        if self.evaluation_min_public_prs < 300:
            raise ValueError("EVOAGENT_EVALUATION_MIN_PUBLIC_PRS must be at least 300")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        if environ is None:
            environ = dict(os.environ)
            load_dotenv(target=environ)
        get = environ.get

        def _int(name: str, default: int) -> int:
            value = int(get(name, str(default)))
            if value <= 0:
                raise ValueError("%s must be positive" % name)
            return value

        def _bool(name: str, default: bool = False) -> bool:
            value = get(name, str(default)).strip().lower()
            if value in {"1", "true", "yes", "on"}:
                return True
            if value in {"0", "false", "no", "off"}:
                return False
            raise ValueError(f"{name} must be a boolean")

        def _non_negative_int(name: str, default: int) -> int:
            value = int(get(name, str(default)))
            if value < 0:
                raise ValueError("%s must be non-negative" % name)
            return value

        provider = get("EVOAGENT_LLM_PROVIDER", "local")
        profile = get("EVOAGENT_REVIEW_PROFILE", "classic")
        base_url = get("EVOAGENT_LLM_BASE_URL", "").rstrip("/")
        api_key = get("EVOAGENT_LLM_API_KEY", "")
        model = get("EVOAGENT_LLM_MODEL", "")
        local = _provider(provider, base_url, api_key, model) == "local"
        engine = get("EVOAGENT_REVIEW_ENGINE", "local" if local and profile != "evidence" else "agentic")
        if engine == "agentic" and local:
            raise ValueError("agentic review requires a configured model")

        return cls(
            host=get("EVOAGENT_HOST", "127.0.0.1"),
            port=_int("EVOAGENT_PORT", 8080),
            db_path=get("EVOAGENT_DB_PATH", "evoagent.db"),
            max_diff_bytes=_int("EVOAGENT_MAX_DIFF_BYTES", 1024 * 1024),
            max_steps=_int("EVOAGENT_MAX_STEPS", 8),
            timeout_seconds=_int("EVOAGENT_TIMEOUT_SECONDS", 120),
            llm_base_url=base_url,
            llm_api_key=api_key,
            llm_model=model,
            github_webhook_secret=get("EVOAGENT_GITHUB_WEBHOOK_SECRET", ""),
            github_token=get("EVOAGENT_GITHUB_TOKEN", ""),
            auto_post_review=_bool("EVOAGENT_AUTO_POST_REVIEW"),
            database_url=get("EVOAGENT_DATABASE_URL", ""),
            redis_url=get("EVOAGENT_REDIS_URL", ""),
            async_workers=_int("EVOAGENT_ASYNC_WORKERS", 2),
            memory_enabled=_bool("EVOAGENT_MEMORY_ENABLED", True),
            memory_recall_limit=_int("EVOAGENT_MEMORY_RECALL_LIMIT", 6),
            memory_working_ttl_seconds=_int(
                "EVOAGENT_MEMORY_WORKING_TTL_SECONDS", 86400
            ),
            skills_dir=get("EVOAGENT_SKILLS_DIR", "skills" if os.path.isdir("skills") else str(resource_directory("skills"))),
            github_app_id=get("EVOAGENT_GITHUB_APP_ID", ""),
            github_app_slug=get("EVOAGENT_GITHUB_APP_SLUG", ""),
            github_private_key_path=get("EVOAGENT_GITHUB_PRIVATE_KEY_PATH", ""),
            public_base_url=get("EVOAGENT_PUBLIC_BASE_URL", "http://127.0.0.1:8080").rstrip("/"),
            llm_provider=provider,
            deepseek_api_key=get("EVOAGENT_DEEPSEEK_API_KEY", ""),
            openrouter_api_key=get("EVOAGENT_OPENROUTER_API_KEY", ""),
            openrouter_site_url=get("EVOAGENT_OPENROUTER_SITE_URL", ""),
            openrouter_app_name=get("EVOAGENT_OPENROUTER_APP_NAME", "DiffLedger"),
            eval_max_cases=_int("EVOAGENT_EVAL_MAX_CASES", 5),
            eval_min_cases=_int("EVOAGENT_EVAL_MIN_CASES", 3),
            eval_min_improvement=float(get("EVOAGENT_EVAL_MIN_IMPROVEMENT", "0.01")),
            eval_min_holdout_cases=_non_negative_int("EVOAGENT_EVAL_MIN_HOLDOUT_CASES", 2),
            eval_max_metric_regression=float(
                get("EVOAGENT_EVAL_MAX_METRIC_REGRESSION", "0")
            ),
            auth_required=_bool("EVOAGENT_AUTH_REQUIRED", False),
            auth_secret=get("EVOAGENT_AUTH_SECRET", ""),
            bootstrap_admin_username=get("EVOAGENT_BOOTSTRAP_ADMIN_USERNAME", ""),
            bootstrap_admin_password=get("EVOAGENT_BOOTSTRAP_ADMIN_PASSWORD", ""),
            default_tenant_id=get("EVOAGENT_DEFAULT_TENANT_ID", "default"),
            session_ttl_seconds=_int("EVOAGENT_SESSION_TTL_SECONDS", 3600),
            webhook_max_age_seconds=_int("EVOAGENT_WEBHOOK_MAX_AGE_SECONDS", 600),
            queue_max_attempts=_int("EVOAGENT_QUEUE_MAX_ATTEMPTS", 3),
            review_engine=engine,
            review_profile=profile,
            policy_file=get("EVOAGENT_REVIEW_POLICY", ""),
            github_context=_bool("EVOAGENT_GITHUB_CONTEXT", False),
            process_role=get("EVOAGENT_PROCESS_ROLE", "all"),
            tenant_concurrency=_non_negative_int("EVOAGENT_TENANT_CONCURRENCY", 0),
            repository_concurrency=_non_negative_int("EVOAGENT_REPOSITORY_CONCURRENCY", 0),
            tenant_reviews_per_minute=_non_negative_int("EVOAGENT_TENANT_REVIEWS_PER_MINUTE", 0),
            queue_lease_seconds=_int("EVOAGENT_QUEUE_LEASE_SECONDS", 60),
            repair_test_command=get("EVOAGENT_REPAIR_TEST_COMMAND", ""),
            repair_verify_timeout_seconds=_int("EVOAGENT_REPAIR_VERIFY_TIMEOUT_SECONDS", 120),
            otel_endpoint=get("EVOAGENT_OTEL_ENDPOINT", ""),
            otel_service_name=get("EVOAGENT_OTEL_SERVICE_NAME", "diffledger"),
            alert_failure_rate=float(get("EVOAGENT_ALERT_FAILURE_RATE", "0.20")),
            alert_min_samples=_int("EVOAGENT_ALERT_MIN_SAMPLES", 10),
            alert_window_seconds=_int("EVOAGENT_ALERT_WINDOW_SECONDS", 900),
            alert_webhook_url=get("EVOAGENT_ALERT_WEBHOOK_URL", ""),
            alert_smtp_host=get("EVOAGENT_ALERT_SMTP_HOST", ""),
            alert_email_to=get("EVOAGENT_ALERT_EMAIL_TO", ""),
            continuous_eval_seconds=_non_negative_int(
                "EVOAGENT_CONTINUOUS_EVAL_SECONDS", 0
            ),
            agent_token_budget=_int("EVOAGENT_AGENT_TOKEN_BUDGET", 8000),
            agent_time_budget_seconds=_int("EVOAGENT_AGENT_TIME_BUDGET_SECONDS", 60),
            agent_context_window_tokens=_int(
                "EVOAGENT_AGENT_CONTEXT_WINDOW_TOKENS", 32768
            ),
            agent_context_input_tokens=_int(
                "EVOAGENT_AGENT_CONTEXT_INPUT_TOKENS", 20000
            ),
            context_diff_token_budget=_int(
                "EVOAGENT_CONTEXT_DIFF_TOKEN_BUDGET", 12000
            ),
            context_observation_token_budget=_int(
                "EVOAGENT_CONTEXT_OBSERVATION_TOKEN_BUDGET", 4000
            ),
            context_recent_observations=_non_negative_int(
                "EVOAGENT_CONTEXT_RECENT_OBSERVATIONS", 2
            ),
            context_map_chunk_tokens=_int(
                "EVOAGENT_CONTEXT_MAP_CHUNK_TOKENS", 3000
            ),
            enabled_agents=get(
                "EVOAGENT_ENABLED_AGENTS",
                "lead,security,correctness-reliability,critic",
            ),
            llm_input_cost_per_million=float(
                get("EVOAGENT_LLM_INPUT_COST_PER_MILLION", "0")
            ),
            llm_output_cost_per_million=float(
                get("EVOAGENT_LLM_OUTPUT_COST_PER_MILLION", "0")
            ),
            evaluation_min_public_prs=_int(
                "EVOAGENT_EVALUATION_MIN_PUBLIC_PRS", 300
            ),
            evaluation_min_f1_improvement=float(
                get("EVOAGENT_EVALUATION_MIN_F1_IMPROVEMENT", "0.03")
            ),
            evaluation_min_high_risk_improvement=float(
                get("EVOAGENT_EVALUATION_MIN_HIGH_RISK_IMPROVEMENT", "0.05")
            ),
        )
