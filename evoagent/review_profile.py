"""Runtime facts and the compatibility boundary for review reuse."""

from functools import lru_cache
import hashlib
import json
from pathlib import Path


REVIEW_VERSION = "behavior-v2"


def fingerprint(*parts):
    encoded = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


@lru_cache(maxsize=1)
def _code_version():
    # A commit alone does not identify a dirty checkout or an installed wheel.
    root = Path(__file__).resolve().parent.parent
    files = []
    for package in ("evoagent", "diffledger"):
        for path in sorted((root / package).rglob("*.py")):
            files.append((path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()))
    return fingerprint(files)


def review_profile(settings, client, context_mode, reviewer="contract-reviewer", *, rules=()):
    facts = {
        "reviewer": reviewer, "model": getattr(client, "model", ""),
        "provider": getattr(client, "provider", ""),
        "contract_review": reviewer == "contract-reviewer",
        "review_version": REVIEW_VERSION if reviewer == "contract-reviewer" else "lead-workers-v3",
        "context_mode": context_mode, "code_version": _code_version(),
        "budgets": {key: getattr(settings, key) for key in (
            "agent_token_budget", "agent_time_budget_seconds", "timeout_seconds",
            "agent_context_window_tokens", "agent_context_input_tokens",
        )},
        # Reports can leave the service. Distinguish working directories without
        # disclosing operator paths, account names or endpoint URLs.
        "working_directory_id": fingerprint(Path.cwd())[:16],
    }
    config = {key: getattr(settings, key) for key in (
        "contract_checkout", "contract_repository", "enabled_agents", "context_diff_token_budget",
        "context_observation_token_budget", "context_recent_observations", "context_map_chunk_tokens",
        "llm_input_cost_per_million", "llm_output_cost_per_million", "max_steps", "max_diff_bytes",
        "memory_enabled", "memory_recall_limit",
    )}
    facts["profile"] = fingerprint(facts, config, rules, getattr(client, "base_url", ""))
    return facts
