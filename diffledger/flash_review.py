"""Run a bounded diff-only review without inheriting the server's configuration."""

import json
import os
import re
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from evoagent.config import Settings
from evoagent.diff_parser import parse_unified_diff
from evoagent.llm import ModelRequestError
from evoagent.review.planner import ChangePlanner
from evoagent.service import ReviewService

MAX_DIFF_BYTES = 96 * 1024


class FlashReviewError(RuntimeError):
    """A safe status for the caller. Provider payloads must stay private."""


class FlashUnavailable(FlashReviewError):
    """Only provider failures may switch to a provisional static review."""

    def __init__(self, reason):
        super().__init__(f"Flash unavailable ({reason}).")


def valid_deployment(base_url: str, model: str) -> bool:
    """Accept a plain HTTPS API root and a single deployment ID, never a full request URL."""
    root = re.fullmatch(
        r"https://(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?(?:/[\w-][\w.-]*)*",
        base_url, re.ASCII,
    )
    if not root or base_url.endswith("/chat/completions"):
        return False
    if not 1 <= int(root["port"] or 443) <= 65535:
        return False
    if any(not label.strip("-") for label in root["host"].split(".")):
        return False
    return bool(re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", model, re.ASCII))


def _settings(directory: Path, api_key: str, endpoint: str, model: str) -> Settings:
    policy = directory / "policy.json"
    policy.write_text(json.dumps({"defaults": {
        "models": [model], "model_endpoints": [endpoint],
        "max_calls": 14, "max_tokens": 96_000,
        "allow_repair": False, "allow_comments": False, "allow_checks": False,
    }}), encoding="utf-8")
    # Explicit mapping prevents dotenv, checkout policy, deployment credentials
    # and a PR-controlled skills directory from entering the review process.
    return Settings.from_env({
        "EVOAGENT_DB_PATH": str(directory / "review.sqlite"),
        "EVOAGENT_SKILLS_DIR": str(directory / "skills"),
        "EVOAGENT_REVIEW_POLICY": str(policy),
        "EVOAGENT_MEMORY_ENABLED": "false",
        "EVOAGENT_REVIEW_ENGINE": "agentic",
        "EVOAGENT_REVIEW_PROFILE": "classic",
        "EVOAGENT_LLM_PROVIDER": "deepseek",
        "EVOAGENT_LLM_BASE_URL": endpoint,
        "EVOAGENT_LLM_MODEL": model,
        "EVOAGENT_DEEPSEEK_API_KEY": api_key,
        "EVOAGENT_MAX_DIFF_BYTES": str(MAX_DIFF_BYTES),
        "EVOAGENT_AGENT_TIME_BUDGET_SECONDS": "120",
        "EVOAGENT_TIMEOUT_SECONDS": "150",
    })


def _require_flash_worker(report: dict, model: str) -> None:
    execution = report["execution"]
    calls = execution["model_call_log"]
    if (report["run_mode"]["effective"] != "agentic"
            or execution["snapshot"]["mode"] != "diff"
            or execution["llm_calls"] != len(calls)
            or any(c["model"] != model or c["provider"] != "deepseek" for c in calls)):
        raise FlashReviewError("Unexpected review mode or model.")
    # A lead can delegate successfully while all initial workers fail. A task
    # can still reach SUCCESS in that case, with only rule-based observations.
    completed = {
        row["worker"] for row in report["collaboration"]["worker_results"]
        if row["status"] == "completed" and row["revision_round"] == 0
    }
    workers = completed & {"correctness-reliability", "security"}
    if not any(c["ok"] is True and c["role"] in workers for c in calls):
        raise FlashReviewError("No completed Flash review worker.")


def run_flash_review(
    repository: str, number: int, diff: str, base_sha: str, head_sha: str, api_key: str,
) -> dict:
    """Return an unpublished report. Callers must surface incomplete coverage."""
    # The protected environment owns all three values. Never mix a private key
    # with a default endpoint from the server or a PR-controlled configuration.
    endpoint = os.environ.get("DIFFLEDGER_REVIEW_BASE_URL", "").rstrip("/")
    model = os.environ.get("DIFFLEDGER_REVIEW_MODEL", "")
    if not api_key or not api_key.strip() or not valid_deployment(endpoint, model):
        raise FlashReviewError("Missing or invalid Flash deployment settings.")
    if len(diff.encode("utf-8")) > MAX_DIFF_BYTES:
        raise FlashReviewError("PR diff exceeds the Flash review size limit.")
    try:
        parsed = parse_unified_diff(diff)
        if not any(ChangePlanner.is_reviewable(line.path) for line in parsed.added_lines):
            raise FlashReviewError("No reviewable additions in this PR.")
        with TemporaryDirectory(prefix="diffledger-flash-") as directory:
            settings = _settings(Path(directory), api_key, endpoint, model)
            with closing(ReviewService(settings)) as service:
                # Only this pinned deployment must echo the exact model ID on every response.
                service.chat_client.require_model_match = True
                task = service.create_review(
                    repository, diff, number, source="github", base_sha=base_sha, head_sha=head_sha,
                )
        if task["state"] != "SUCCESS":
            raise FlashReviewError("Review did not complete.")
        report = task["report"]
        _require_flash_worker(report, model)
        return report
    except ModelRequestError as exc:
        reason = f"HTTP {exc.status}" if exc.status is not None else exc.kind
        raise FlashUnavailable(reason) from None
    except FlashReviewError:
        raise
    except Exception:
        raise FlashReviewError("Flash review failed before a verified report was available.") from None
