"""A review can complete even when some of its source was never examined."""

from collections import Counter
from hashlib import sha256
import re

from diffledger import __version__
from ..diff_parser import decode_git_path, file_header_path, iter_diff_lines, parse_unified_diff
from ..models import ReviewReport
from .planner import ChangePlanner


def _metadata_path(header):
    # A filename can contain the string " b/". Prefer a split where both paths agree.
    value = header[len("diff --git "):]
    for split in re.finditer(" b/", value):
        if value[2:split.start()] == value[split.start()+3:]:
            return value[2:split.start()]
    match = re.fullmatch(r'("a/.*?"|a/.*?) ("b/.*"|b/.*)', value)
    return file_header_path("+++ " + match[2]) if match else ""


def inventory(diff):
    entries = []
    section = {}
    old = ""
    for kind, row in iter_diff_lines(diff, metadata=True):
        if kind == "boundary":
            section = {"path": _metadata_path(row), "kind": "metadata"}
            entries.append(section)
            old = ""
        elif kind == "old-file":
            if not section or "added" in section:
                section = {}
                entries.append(section)
            old = file_header_path(row)
        elif kind == "new-file":
            current = file_header_path(row)
            path = old if current == "/dev/null" else current
            operation = "modify"
            if old == "/dev/null":
                operation = "add"
            elif current == "/dev/null":
                operation = "delete"
            elif old and old != current:
                operation = "rename"
                section["previous"] = old
            section.update(path=path, kind=operation, added=0, removed=0)
        elif kind == "body" and "added" in section:
            section["added"] += int(row.startswith("+"))
            section["removed"] += int(row.startswith("-"))
        elif kind == "metadata" and section:
            if row.startswith("rename from "):
                section["previous"] = decode_git_path(row[12:])
            elif row.startswith("rename to "):
                section.update(path=decode_git_path(row[10:]), kind="rename")
            else:
                section["kind"] = "binary"
    return entries


def coverage(diff, visited, *, reasons=(), excluded=None, failed=None, removals=()):
    files = inventory(diff)
    seen = set(visited)
    excluded = excluded or {}
    failed = failed or {}
    incomplete = list(reasons)
    try:
        for _ in iter_diff_lines(diff, strict=True):
            pass
    except ValueError:
        incomplete.append("malformed-diff")
    for entry in files:
        path = entry.get("path", "")
        reason = ""
        status = "unreviewed"
        if not path:
            reason = "unresolved-path"
        elif path in excluded:
            status, reason = "excluded", excluded[path]
        elif entry["kind"] == "binary" or not ChangePlanner.is_reviewable(path):
            status, reason = "excluded", "binary-or-generated"
        elif path in failed:
            reason = failed[path]
        elif not entry.get("added") and entry.get("removed") and path in removals:
            status = "reviewed"
        elif not entry.get("added"):
            reason = "deletion-needs-context" if entry.get("removed") else "metadata-only"
        elif "malformed-diff" in incomplete:
            reason = "malformed-diff"
        elif path not in seen:
            reason = "not-reviewed"
        else:
            status = "reviewed"
        entry.update(status=status, reason=reason)
    counts = Counter(f["status"] for f in files)
    if not files and diff.strip():
        incomplete.append("missing-file-headers")
    if incomplete or counts["unreviewed"]:
        status = "partial"
    elif counts["excluded"] and not counts["reviewed"]:
        status = "excluded"
    else:
        status = "complete" if files else "empty"
    return dict(status=status, files=files, total=len(files), reviewed=counts["reviewed"],
                unreviewed=counts["unreviewed"], excluded=counts["excluded"],
                reasons=list(dict.fromkeys(incomplete)))


def describe(report, diff, options):
    """Same revision and coverage contract for the harness and the detailed CLI."""
    from .reconciler import FindingReconciler
    for finding in report.findings:
        finding.gate["finding_id"] = FindingReconciler.identity(finding)
    execution = report.execution
    revision = {
        "base_sha": options.get("base_sha"),
        "head_sha": options.get("head_sha"),
        "diff_sha256": sha256(diff.encode()).hexdigest(),
        "engine": report.reviewer, "version": __version__,
    }
    execution["revision"] = revision
    if report.reviewer == "local-rules":
        report.run_mode.setdefault("requested", "local")
        report.run_mode.update(effective="local", model_configured=False)
        execution.update(llm_calls=0, total_tokens=0, cost_usd=0)
    failures = list(execution.get("coverage_gaps", []))
    if any(a.get("status") == "failed" for a in report.collaboration.get("worker_results", [])):
        failures.append("worker-failed")
    status = coverage(diff, report.files_reviewed, reasons=failures,
                      excluded=execution.get("excluded_files"), failed=execution.get("failed_files"),
                      removals=execution.get("behavior", {}).get("examined", ()))
    execution["coverage"] = status
    report.files_reviewed = [f["path"] for f in status["files"] if f["status"] == "reviewed"]
    if status["status"] in ("partial", "excluded"):
        if report.risk == "low":
            report.risk = "unknown"
        report.summary = (f"Coverage {status['status']}. Examined {status['reviewed']} of "
                          f"{status['total']} files. Found {len(report.findings)} issues. "
                          "Check the unreviewed and excluded paths.")
    return report


def local_report(diff, options):
    from ..harness import ReviewHarness
    from ..reviewer import LocalRuleReviewer

    from .policy import Policies
    from .workspace import Workspace

    repository = options.get("repository", "local")
    policy = Policies.load(options.get("policy")).resolve(options.get("tenant", "default"), repository)
    workspace = Workspace.prepare(policy, diff, options)
    parsed = parse_unified_diff(workspace.diff)
    findings = LocalRuleReviewer().review(workspace.diff, parsed)
    risk = ReviewHarness._risk(findings)
    summary = ReviewHarness._summary(findings, len(parsed.files), risk)
    report = ReviewReport(repository, None, summary, risk, findings, parsed.files)
    workspace.annotate(report, options)
    return describe(report, diff, options)
