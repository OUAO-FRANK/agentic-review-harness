"""Build line-anchored GitHub reviews and suppress previously published findings."""

import hashlib
import re

from .diff_parser import parse_unified_diff
from .review.incremental import matches_webhook, pull_revision


_MARKER = re.compile(r"<!-- (agentic-review:(?:finding|fix):[0-9a-f]{16}) -->")


def _fingerprint(value):
    normalized = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _finding_identity(finding):
    return _fingerprint("\0".join((
        finding.get("path", ""), str(finding.get("line", "")),
        finding.get("rule_id") or "", finding.get("cwe") or "",
    )))


def build_review_payload(report, commit_id, changed_lines=None, confirmed_markers=()):
    comments = []
    summary_findings = []
    changed_lines = set(changed_lines or ())
    if not report.get("execution", {}).get("allow_inline", True):
        changed_lines.clear()
    for finding in report.get("findings") or []:
        path, line = finding.get("path", ""), finding.get("line")
        identity = _finding_identity(finding)
        details = (
            "**%s · %s**\n\n%s\n\nEvidence: `%s`"
            % (finding.get("severity", "medium").upper(), finding.get("title", "Finding"),
               finding.get("explanation", ""), finding.get("evidence", ""))
        )
        side = (finding.get("gate") or {}).get("side", "head")
        if side == "head" and path and type(line) is int and line > 0 and (path, line) in changed_lines:
            body = "<!-- agentic-review:finding:%s -->\n" % identity
            fix = (finding.get("fix") or "").strip()
            if fix:
                fix_id = _fingerprint("\0".join((
                    path, finding.get("rule_id") or "", finding.get("evidence") or "", fix,
                )))
                body += "<!-- agentic-review:fix:%s -->\n" % fix_id
            body += details
            comments.append({"path": path, "line": line, "side": "RIGHT", "body": body})
        else:
            marker = "summary-finding:" + _fingerprint(commit_id + "\0" + identity + "\0" + details)
            if marker in confirmed_markers:
                continue
            summary_findings.append({
                "finding_id": identity, "marker": marker, "path": path, "line": line,
                "body": details,
            })
    summary = report.get("summary") or "Automated review"
    if summary_findings:
        summary += "\n\nFindings without an inline diff location:\n" + "\n".join(
            "### %s:%s\n\n%s" % (
                item["path"], item["line"], item["body"],
            ) for item in summary_findings
        )
    return {
        "commit_id": commit_id, "event": "COMMENT", "body": summary,
        "comments": comments, "summary_findings": summary_findings,
    }


def _markers(body):
    # Generated markers precede the review text. Ignore matching lines in quoted evidence.
    return {match[1] for line in body.splitlines()[:2] if (match := _MARKER.fullmatch(line))}


def filter_unpublished(comments, existing_comments, confirmed_markers=()):
    seen = set(confirmed_markers)
    for item in existing_comments:
        body = item.get("body") if isinstance(item, dict) else item
        seen.update(_markers(body or ""))
    unpublished = []
    for comment in comments:
        markers = _markers(comment["body"])
        if not markers & seen:
            unpublished.append(comment)
            seen.update(markers)
    return unpublished


def prepare_review(client, repository, number, report, reviewed_diff, confirmed_markers=(), *,
                   webhook_revision=None):
    def current_revision():
        pull = client.get_pull_request(repository, number)
        if webhook_revision and not matches_webhook(pull, repository, number, webhook_revision):
            return None
        return None if pull.get("state") == "closed" else pull_revision(pull)

    revision = current_revision()
    if not revision:
        return
    url = "https://api.github.com/repos/%s/pulls/%d" % (repository, number)
    scope = (report.get("collaboration") or {}).get("review_scope")
    requested = report.get("execution", {}).get("revision", {})
    if requested.get("head_sha") and requested["head_sha"] != revision[1]:
        return
    if scope and (scope["base_sha"], scope["head_sha"]) != revision:
        return
    full_diff = client.fetch_diff(url)
    incremental = scope and scope.get("mode") == "incremental"
    if not incremental and full_diff != reviewed_diff:
        return
    reviewed_lines = {(item.path, item.line, item.content) for item in parse_unified_diff(reviewed_diff).added_lines}
    changed_lines = {
        (item.path, item.line) for item in parse_unified_diff(full_diff).added_lines
        if (item.path, item.line, item.content) in reviewed_lines
    }
    payload = build_review_payload(report, revision[1], changed_lines, confirmed_markers)
    if incremental:
        payload["body"] = "Incremental review from `%s` to `%s`.\n\n%s" % (
            scope["anchor_sha"][:12], scope["head_sha"][:12], payload["body"],
        )
    if payload["comments"]:
        payload["comments"] = filter_unpublished(
            payload["comments"], client.list_review_comments(repository, number), confirmed_markers,
        )
    if report.get("findings") and not payload["comments"] and not payload["summary_findings"]:
        return
    if current_revision() != revision:
        return
    return payload


def publication_markers(payload):
    markers = {marker for comment in payload["comments"] for marker in _markers(comment["body"])}
    markers.update(item["marker"] for item in payload.get("summary_findings", ()))
    if markers:
        return sorted(markers)
    return ["summary:" + _fingerprint(payload["commit_id"] + "\0" + payload["body"])]
