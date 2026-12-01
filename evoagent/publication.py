"""Build line-anchored GitHub reviews and suppress previously published findings."""

import hashlib
import json
import re


def _fingerprint(value):
    normalized = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _finding_identity(finding):
    return _fingerprint("\0".join((
        finding.get("path", ""), str(finding.get("line", "")),
        finding.get("rule_id", ""), finding.get("cwe", ""),
    )))


def build_review_payload(report, commit_id, changed_lines=None):
    comments = []
    summary_findings = []
    changed_lines = set(changed_lines or ())
    for finding in report.get("findings") or []:
        path, line = finding.get("path", ""), finding.get("line")
        identity = _finding_identity(finding)
        body = (
            "<!-- agentic-review:finding:%s -->\n" % identity
            + "<!-- agentic-review:fix:%s -->\n" % _fingerprint(finding.get("fix", ""))
            + "**%s · %s**\n\n%s\n\nEvidence: `%s`"
            % (finding.get("severity", "medium").upper(), finding.get("title", "Finding"),
               finding.get("explanation", ""), finding.get("evidence", ""))
        )
        if path and isinstance(line, int) and line > 0 and (path, line) in changed_lines:
            comments.append({"path": path, "line": line, "side": "RIGHT", "body": body})
        else:
            summary_findings.append({
                "finding_id": identity, "path": path, "line": line,
                "body": body,
            })
    summary = report.get("summary") or "Automated review"
    if summary_findings:
        summary += "\n\nFindings without an inline diff location:\n" + "\n".join(
            "- %s:%s %s" % (
                item["path"], item["line"], item["body"].splitlines()[1],
            ) for item in summary_findings
        )
    return {
        "commit_id": commit_id, "event": "COMMENT", "body": summary,
        "comments": comments, "summary_findings": summary_findings,
    }


def filter_unpublished(comments, existing_comments):
    existing = "\n".join(
        item.get("body", "") if isinstance(item, dict) else str(item)
        for item in existing_comments
    )
    return [
        comment for comment in comments
        if not any(
            marker in existing for marker in (
                comment["body"].split("-->")[0] + "-->",
                comment["body"].split("-->")[1].strip() + "-->",
            )
        )
    ]
