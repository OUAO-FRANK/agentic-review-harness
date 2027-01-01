"""Review one trusted GitHub PR event. Pull request content is data, never a checkout."""

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from evoagent.access import valid_repository
from evoagent.diff_parser import parse_unified_diff
from evoagent.gates import FindingGate, attach_scanner_evidence
from evoagent.github import GitHubClient
from evoagent.publication import build_review_payload
from evoagent.review.behavior import confirmed_findings, inspect_change
from evoagent.review.coverage import coverage
from evoagent.review.incremental import StalePullRequest, eligible_pull, normalize_sha, pull_revision, select_diff
from evoagent.review.pipeline import _file_patches
from evoagent.review.planner import ChangePlanner
from evoagent.review.policy import Policies, valid_path
from evoagent.review.snapshot import capture
from evoagent.reviewer import HARDCODED_SECRET, LocalRuleReviewer

from .flash_review import FlashReviewError, FlashUnavailable, MAX_DIFF_BYTES, run_flash_review


class ReviewError(RuntimeError):
    """Only fixed operator messages may be printed in public Actions logs."""


def _published(client, repo, number, head, *markers):
    """Read verified bot receipts for this revision in one pass."""
    receipts = {}
    for item in client.list_reviews(repo, number):
        user = item.get("user") or {}
        if (user.get("login") != "github-actions[bot]" or user.get("id") != 41898282
                or item.get("state") != "COMMENTED" or item.get("commit_id") != head):
            continue
        marker = (item.get("body") or "").partition("\n")[0].removesuffix("\r")
        if marker not in markers:
            continue
        review_id = item.get("id")
        if type(review_id) is not int or review_id <= 0 or receipts.get(marker, review_id) != review_id:
            raise ReviewError("Invalid or ambiguous GitHub review receipt.")
        receipts[marker] = review_id
    return receipts


def _has_credential(text):
    return (any(HARDCODED_SECRET.search(line) for line in text.splitlines())
            or re.search(r"-----BEGIN [^\n]*PRIVATE KEY-----|\b(?:sk-|ak-|gh[pousr]_|github_pat_)[a-zA-Z0-9_-]{20,}", text))


def _check_diff(diff, totals):
    if len(diff.encode("utf-8")) > MAX_DIFF_BYTES:
        raise ReviewError("Diff exceeds the review limit. No data sent.")
    status = coverage(diff, (), totals=totals)
    if status["reasons"] or not status["files"] or "\ufffd" in diff:
        raise ReviewError("Incomplete or invalid GitHub diff. No data sent.")
    for entry in status["files"]:
        for path in (entry["path"], entry.get("previous", entry["path"])):
            name = path.rsplit("/", 1)[-1].lower()
            if (not valid_path(path) or name == ".env" or name.startswith(".env.")
                    or name.endswith((".key", ".pem", ".p12", ".pfx", ".jks"))
                    or name in {"id_rsa", "id_ed25519", "credentials.json", ".npmrc", ".pypirc", ".netrc"}):
                raise ReviewError("Restricted path in this diff. No data sent.")
    if _has_credential(diff):
        raise ReviewError("Possible credential in this diff. No data sent.")


def _plain(value, limit=360):
    """Treat repository and model text as text, not Markdown or notifications."""
    raw = str(value or "")
    if _has_credential(raw):
        return "（已隐藏可能的凭据）"
    # Check the entire field before truncating it, including model-generated suggestions.
    host = urlsplit(os.environ.get("DIFFLEDGER_REVIEW_BASE_URL", "")).hostname
    private = [host, os.environ.get("DIFFLEDGER_REVIEW_MODEL")]
    private.extend(term.strip() for term in os.environ.get("DIFFLEDGER_REVIEW_PRIVATE_TERMS", "").split(","))
    text = " ".join(raw.split())
    if any(term and term.casefold() in text.casefold() for term in private):
        return "（已隐藏部署信息）"
    text = text[:limit]
    text = text.translate(str.maketrans("@<>[]!`#\\", "＠＜＞［］！｀＃／"))
    return re.sub(r"(?i)https?://|www\.", "[link] ", text)


def _matches_patch(candidate, added):
    path, line = candidate.get("path"), candidate.get("line")
    quote = str(candidate.get("evidence") or "").strip().splitlines()
    return (isinstance(path, str) and type(line) is int and quote and added.get((path, line))
            and all(added.get((path, line + i)) == text.strip() for i, text in enumerate(quote)))


def _coverage_notice(stats, failed_calls, pending):
    # Only fixed descriptions may go into public reviews. A gap can be evidence
    # still awaiting confirmation even when every file was examined.
    descriptions = {
        "call-budget": "调用次数已达上限",
        "token-budget": "令牌用量已达上限",
        "time-budget": "审查时间已达上限",
        "worker-failed": "部分审查任务未完成",
        "worker-diff-truncated": "部分变更因上下文限制被截断",
        "invalid-worker-candidate": "部分候选问题的定位无效",
        "human-review-required": "部分证据仍需人工核实",
        "source-check-incomplete": "仓库源码核验不完整",
        "model-unavailable": "模型审查未完成",
    }
    reasons = stats.get("reasons", ())
    details = [label for code, label in descriptions.items() if code in reasons]
    if stats["excluded"]:
        details.append(f"有 {stats['excluded']} 个文件被排除")
    if failed_calls:
        details.append("部分模型调用失败")
    if pending and "human-review-required" not in reasons:
        details.append("部分证据仍需人工核实")
    if stats["reviewed"] == stats["total"] and not stats["excluded"] and details:
        return "**复核未完成**。" + "。".join(details) + "。"
    return "**覆盖不完整**。" + "。".join(details + ["请人工检查未覆盖的变更"]) + "。"


def _payload(report, head, diff, marker, *, summary_only=False):
    run = report["execution"]
    stats = run["coverage"]
    findings = report["findings"]
    added = {(row.path, row.line): row.content.strip() for row in parse_unified_diff(diff).added_lines}
    # Do not quote raw evidence in a public thread or expose internal agent traces.
    notes = []
    for f in findings[:10]:
        location = (f["path"], f["line"])
        if location not in added or f.get("gate", {}).get("side") == "base":
            continue
        note = dict(f, title=_plain(f["title"], 140), severity=_plain(f["severity"], 12),
                    evidence=_plain(f"{f['path']}:{f['line']}", 160), explanation=_plain(f["explanation"]))
        if f.get("fix"):
            note["explanation"] += "\n\n建议：" + _plain(f["fix"])
        notes.append(note)
    pending = {}
    confirmed = {(f["path"], f["line"]) for f in findings}
    for row in run.get("candidates", ()):
        candidate = row.get("raw") or {}
        location = (candidate.get("path"), candidate.get("line"))
        if (row.get("status") == "needs-review" and _matches_patch(candidate, added)
                and location not in confirmed):
            clue = _plain(candidate.get("title"), 160)
            if candidate.get("fix"):
                clue += "。建议：" + _plain(candidate["fix"], 240)
            pending.setdefault(location, clue)

    degraded = run.get("flash_unavailable")
    partial = stats["status"] != "complete" or stats["excluded"] or run["failed_model_calls"] or pending
    summary = [
        marker, "## DiffLedger · 静态检查" if degraded or not run["llm_calls"] else "## DiffLedger · DeepSeek V4 Flash",
        f"提交 `{head[:12]}` · 已审查 {stats['reviewed']}/{stats['total']} 个文件 · 已确认 {len(findings)} 项",
    ]
    if degraded:
        summary.append("**DeepSeek V4 Flash 未完成**。以下仅包含静态检查结果，不能据此判断变更没有问题。"
                       "服务恢复后可重新运行本次审查，结果将更新在此处。")
    if partial:
        summary.append(_coverage_notice(stats, run["failed_model_calls"], pending))
    elif not findings:
        summary.append("本次审查范围内未发现可确认的问题。")
    if len(notes) < len(findings):
        summary.append(f"其中 {len(notes)} 项可定位到新增行，单次最多展示 10 项。")
    if notes and (summary_only or degraded):
        summary.append("### 新增行检查结果\n" + "\n".join(
            f"- `{note['evidence']}` · {note['title']} · {note['explanation']}" for note in notes
        ))
        notes = []
    removed = [f for f in findings if f.get("gate", {}).get("side") == "base"]
    if removed:
        summary.append("### 删除行的行为变化（原版本）\n" + "\n".join(
            f"- `{_plain(f['path'], 160)}:{f['line']}` · {_plain(f['title'])} · {_plain(f['explanation'])}"
            for f in removed[:5]
        ))
    if pending:
        summary.append("### 待人工复核（未计入已确认问题）\n" + "\n".join(
            f"- `{_plain(path, 160)}:{line}` · {title}" for (path, line), title in list(pending.items())[:5]
        ))
    if not degraded:
        tokens = run.get("total_tokens")
        usage = f"{tokens} tokens" if tokens is not None else "用量不完整"
        summary.append(f"模型调用 {run['llm_calls']} 次（失败 {run['failed_model_calls']} 次）· {usage}"
                       "。模型仅接收 PR 差异，长变更可能压缩。Python 调用关系在本地静态核验，未执行 PR 代码。")
    payload = build_review_payload({"summary": "\n\n".join(summary), "findings": notes,
                                    "execution": run}, head, added)
    payload.pop("summary_findings")
    return payload


def _source_check(client, repo, diff, revision, *, scan=False):
    """Read pinned Python sources locally. Neither snapshots nor raw values go to Flash."""
    patch = "".join(text for path, text in _file_patches(diff).items()
                    if path.endswith(".py") and ChangePlanner.is_reviewable(path))
    if not patch:
        return [], [], False, ()
    policy = Policies({}).resolve("default", repo)
    snapshot = capture(policy, patch, *revision, github=client, merge_base=True)
    analysis = inspect_change(snapshot, patch)
    # A bounded search is supporting evidence. Failure to read a pinned input is a coverage gap.
    gaps = set(snapshot.gaps) - {"bounded-source-search", "changed-files-only"}
    gaps.update(analysis["gaps"])
    findings = {}
    scanned = set()
    if scan and snapshot.head:
        # Only corroborate calls in the exact head sources that matched this patch.
        parsed = parse_unified_diff(patch)
        scanned = set(parsed.files).intersection(snapshot.head)
        candidates = [f for f in LocalRuleReviewer().review(patch, parsed) if f.path in scanned]
        attach_scanner_evidence(candidates, parsed, patch, snapshot.head)
        checked = [f for f in candidates if any(
            ref.get("tool") == "diff-ast-analyze" for ref in f.evidence_refs
        )]
        for finding in FindingGate().apply(checked, parsed, diff=patch, sources=snapshot.head).accepted:
            findings[finding.path, finding.line, finding.title] = finding.to_dict()
    for finding in confirmed_findings(analysis, snapshot):
        key = finding.path, finding.line, finding.title
        findings.setdefault(key, finding.to_dict())
    return list(findings.values()), analysis["examined"], bool(gaps), scanned


def _review(client, engine, repo, number, diff, revision, api_key):
    parsed = parse_unified_diff(diff)
    expected = dict(base_sha=revision[0], head_sha=revision[1], diff_sha256=hashlib.sha256(diff.encode()).hexdigest())
    report = {"findings": [], "execution": dict(revision=expected, llm_calls=0, failed_model_calls=0,
                                                total_tokens=0)}
    if any(ChangePlanner.is_reviewable(row.path) for row in parsed.added_lines):
        try:
            report = engine(repo, number, diff, *revision, api_key)
        except FlashUnavailable as exc:
            # Never invent a usage total for a run interrupted after earlier calls.
            print(f"::warning::{exc} Using provisional static checks.")
            report["execution"].update(flash_unavailable=True, llm_calls=None,
                                       failed_model_calls=None, total_tokens=None)
    run = report["execution"]
    if any(run["revision"].get(key) != value for key, value in expected.items()):
        raise ReviewError("Report does not match the requested changes.")

    degraded = bool(run.get("flash_unavailable"))
    verified, removals, incomplete, scanned = _source_check(client, repo, diff, revision, scan=degraded)
    if degraded or not run["llm_calls"]:
        reasons = ["model-unavailable"] if degraded else []
        run["coverage"] = coverage(diff, scanned, removals=removals, reasons=reasons)
    if incomplete:
        stats = run["coverage"]
        stats["status"] = "partial"
        stats.setdefault("reasons", []).append("source-check-incomplete")
    seen = {(f["path"], f["line"], f["title"]) for f in verified}
    return {**report, "findings": verified + [
        f for f in report["findings"] if (f["path"], f["line"], f["title"]) not in seen
    ]}


def review_pull_request(client, repo, number, head, api_key, engine=run_flash_review):
    if not valid_repository(repo) or type(number) is not int or number < 1 or not normalize_sha(head):
        raise ReviewError("Invalid event identity.")
    pull = client.get_pull_request(repo, number)
    if not eligible_pull(pull, repo, number, head):
        return "skipped"
    revision = pull_revision(pull)
    final = f"<!-- diffledger:flash:v1:{head} -->"
    provisional = f"<!-- diffledger:static:v1:{head} -->"
    before = _published(client, repo, number, head, final, provisional)
    if final in before:
        return "already-reviewed"
    try:
        diff, scope = select_diff(client, repo, number, revision, None, max_bytes=MAX_DIFF_BYTES)
    except StalePullRequest:
        return "stale"
    if len(scope.get("pr_totals", {})) != 3:
        raise ReviewError("Missing GitHub change totals.")
    _check_diff(diff, scope["pr_totals"])
    report = _review(client, engine, repo, number, diff, revision, api_key)
    run = report["execution"]
    receipts = _published(client, repo, number, head, final, provisional)
    if final in receipts:
        return "already-reviewed"
    review_id = receipts.get(provisional)
    if provisional in before and before[provisional] != review_id:
        raise ReviewError("Static review receipt changed during inference.")
    marker = provisional if run.get("flash_unavailable") else final
    if review_id and marker == provisional:
        return "already-static"

    # An existing review can only be edited via its body, without new inline comments.
    payload = _payload(report, head, diff, marker, summary_only=bool(review_id))
    if run["llm_calls"]:
        print(f"Flash calls={run['llm_calls']} failed={run['failed_model_calls']} "
              f"tokens={run.get('total_tokens')} coverage={run['coverage']['status']} inline={len(payload['comments'])}")
    else:
        print(f"Static coverage={run['coverage']['status']} inline={len(payload['comments'])}")
    current = client.get_pull_request(repo, number)
    if not eligible_pull(current, repo, number, head) or pull_revision(current) != revision:
        return "stale"
    try:
        if review_id:
            client.update_review(repo, number, review_id, payload["body"])
            result = "updated"
        else:
            created = client.create_review(repo, number, payload)
            review_id = created.get("id") if isinstance(created, dict) else None
            result = "published"
    except (RuntimeError, OSError, ValueError):
        result = "reconciled"
    # A lost response can precede the write becoming visible. Only repeat reads.
    for delay in (0, 1, 2):
        if delay:
            time.sleep(delay)
        observed = _published(client, repo, number, head, marker).get(marker)
        if observed and (review_id is None or (type(review_id) is int and observed == review_id)):
            return result
    raise ReviewError("Unconfirmed review write. Inspect GitHub before rerunning.")


def review_request(event, repo):
    """Use the upstream PR identity, never the workflow_run default branch SHA."""
    run = event["workflow_run"]
    pulls = run["pull_requests"]
    if (event["action"] != "completed" or event["repository"]["full_name"] != repo
            or run["event"] != "pull_request" or run["conclusion"] != "success"
            or run["path"] != ".github/workflows/flash-request.yml"
            or run["repository"]["full_name"] != repo
            or (run["head_repository"] or {}).get("full_name") != repo):
        raise ReviewError("Unexpected review request source.")
    if (len(pulls) != 1 or pulls[0]["base"]["ref"] != "main"
            or pulls[0]["head"]["sha"] != run["head_sha"]):
        raise ReviewError("Missing, stale or ambiguous pull request identity.")
    return pulls[0]["number"], run["head_sha"]


def main():
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_run":
        raise ReviewError("Expected a workflow_run event.")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    repo = os.environ["GITHUB_REPOSITORY"]
    number, head = review_request(event, repo)
    client = GitHubClient(os.environ["GITHUB_TOKEN"])
    # Never fall back to credentials for another provider during a workflow rollout.
    key = os.environ.pop("DIFFLEDGER_REVIEW_API_KEY", "")
    result = review_pull_request(client, repo, number, head, key)
    print(f"DiffLedger PR #{number} status={result}")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except (FlashReviewError, ReviewError) as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        # GitHub errors may include a response body containing untrusted data.
        raise SystemExit(f"Review integration failed ({type(exc).__name__}).") from None
