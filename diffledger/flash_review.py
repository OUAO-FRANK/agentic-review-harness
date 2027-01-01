"""Run a bounded diff-only review without inheriting the server's configuration."""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from evoagent.config import Settings
from evoagent.diff_parser import parse_unified_diff
from evoagent.llm import ModelRequestError
from evoagent.review.planner import ChangePlanner
from evoagent.service import ReviewService

MODEL = "xopdeepseekv4flash0731"
_ENDPOINT = "https://maas-api.cn-huabei-1.xf-yun.com/v2"
MAX_DIFF_BYTES = 96 * 1024


class FlashReviewError(RuntimeError):
    """A safe status for the caller. Provider payloads must stay private."""


class FlashUnavailable(FlashReviewError):
    """Only provider failures may switch to a provisional static review."""

    def __init__(self, reason):
        super().__init__(f"Flash unavailable ({reason}).")


def _settings(directory: Path, api_key: str) -> Settings:
    policy = directory / "policy.json"
    policy.write_text(json.dumps({"defaults": {
        "models": [MODEL], "model_endpoints": [_ENDPOINT],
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
        "EVOAGENT_LLM_BASE_URL": _ENDPOINT,
        "EVOAGENT_LLM_MODEL": MODEL,
        "EVOAGENT_DEEPSEEK_API_KEY": api_key,
        "EVOAGENT_MAX_DIFF_BYTES": str(MAX_DIFF_BYTES),
        "EVOAGENT_AGENT_TIME_BUDGET_SECONDS": "120",
        "EVOAGENT_TIMEOUT_SECONDS": "150",
    })


def _require_flash_worker(report: dict) -> None:
    execution = report["execution"]
    calls = execution["model_call_log"]
    if (report["run_mode"]["effective"] != "agentic"
            or execution["snapshot"]["mode"] != "diff"
            or execution["llm_calls"] != len(calls)
            or any(c["model"] != MODEL or c["provider"] != "deepseek" for c in calls)):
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
    if not api_key or not api_key.strip():
        raise FlashReviewError("An XFYun API key is required.")
    if len(diff.encode("utf-8")) > MAX_DIFF_BYTES:
        raise FlashReviewError("PR diff exceeds the Flash review size limit.")
    try:
        parsed = parse_unified_diff(diff)
        if not any(ChangePlanner.is_reviewable(line.path) for line in parsed.added_lines):
            raise FlashReviewError("No reviewable additions in this PR.")
        with TemporaryDirectory(prefix="diffledger-flash-") as directory:
            with closing(ReviewService(_settings(Path(directory), api_key))) as service:
                # Only this pinned deployment must echo the exact model ID on every response.
                service.chat_client.require_model_match = True
                task = service.create_review(
                    repository, diff, number, source="github", base_sha=base_sha, head_sha=head_sha,
                )
        if task["state"] != "SUCCESS":
            raise FlashReviewError("Review did not complete.")
        report = task["report"]
        _require_flash_worker(report)
        return report
    except ModelRequestError as exc:
        reason = f"HTTP {exc.status}" if exc.status is not None else exc.kind
        raise FlashUnavailable(reason) from None
    except FlashReviewError:
        raise
    except Exception:
        raise FlashReviewError("Flash review failed before a verified report was available.") from None
