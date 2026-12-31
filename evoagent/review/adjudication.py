"""Convert worker, critic and lead responses into publishable finding candidates."""

import json
import math
from typing import Dict, Iterable, List

from ..diff_parser import ParsedDiff
from ..finding_identity import canonical_identity
from ..models import Finding, Severity


def _evidence_by_id(observations: List[dict]) -> Dict[str, dict]:
    values = {}
    for item in observations:
        result = item.get("result")
        if isinstance(result, dict) and result.get("evidence_id") and item.get("ok", True):
            tool = item.get("tool", result.get("tool", ""))
            output = result.get("output")
            sites = []
            if isinstance(output, dict) and tool == "symbol":
                sites = output.get("callers", [])
            if isinstance(output, dict) and tool == "ast_analyze" and output.get("valid") is True:
                sites = [dict(call, path=output.get("path")) for call in output.get("dangerous_calls", [])]
            values[str(result["evidence_id"])] = {
                "evidence_id": result["evidence_id"],
                "tool": tool,
                "sites": [(x.get("path"), x.get("line")) for x in sites if isinstance(x, dict)],
                "output_preview": json.dumps(
                    result.get("output"), ensure_ascii=False, default=str
                )[:2000],
            }
    return values


def worker_findings(result: dict, parsed: ParsedDiff, role: str) -> List[Finding]:
    """Restrict worker results to added lines and evidence observed by that worker."""
    items = result.get("findings")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("worker must return a findings array of objects")
    valid = {(item.path, item.line) for item in parsed.added_lines}
    evidence = _evidence_by_id(result.get("_observations") or [])
    findings = []
    for raw in items:
        path, line = raw.get("path"), raw.get("line")
        if not isinstance(path, str) or type(line) is not int:
            continue
        if (path, line) not in valid:
            continue
        try:
            severity = Severity(str(raw.get("severity", "medium")).lower())
        except ValueError:
            severity = Severity.MEDIUM
        refs = []
        ids = raw.get("evidence_ids")
        for key in ids if isinstance(ids, list) else ():
            if ref := evidence.get(str(key)):
                record = ref.copy()
                if (path, line) in record.pop("sites"):
                    record.update(path=path, line=line)
                refs.append(record)
        chain = raw.get("call_chain") or []
        if not isinstance(chain, list) or len(chain) > 20 or not all(isinstance(x, dict) for x in chain):
            chain = []
        try:
            confidence = float(raw.get("confidence", 0.7))
        except (TypeError, ValueError, OverflowError):
            confidence = 0.0
        if not math.isfinite(confidence) or not 0 <= confidence <= 1:
            confidence = 0.0
        findings.append(Finding(
            rule_id=str(raw.get("rule_id", "LLM-REVIEW"))[:80],
            cwe=str(raw.get("cwe") or "").strip().upper() or None,
            severity=severity, title=str(raw.get("title", "Review finding"))[:200],
            explanation=str(raw.get("explanation", ""))[:4000], path=path, line=line,
            evidence=str(raw.get("evidence", ""))[:500],
            fix=str(raw.get("fix", ""))[:4000], test=str(raw.get("test", ""))[:4000],
            confidence=confidence, evidence_refs=refs,
            call_chain=chain, source=role,
        ))
    return findings


def restore_findings(values):
    findings = []
    for value in values or []:
        try:
            severity = Severity(str(value.get("severity", "medium")))
            findings.append(Finding(
                rule_id=str(value.get("rule_id", "REVIEW")), severity=severity,
                cwe=str(value.get("cwe") or "").strip().upper() or None,
                title=str(value.get("title", "Review finding")),
                explanation=str(value.get("explanation", "")),
                path=str(value.get("path", "")), line=int(value.get("line", 0)),
                evidence=str(value.get("evidence", "")), fix=str(value.get("fix", "")),
                test=str(value.get("test", "")), confidence=float(value.get("confidence", 0.7)),
                evidence_refs=list(value.get("evidence_refs") or []),
                call_chain=list(value.get("call_chain") or []),
                source=str(value.get("source", "unknown")),
            ))
        except (TypeError, ValueError):
            continue
    return findings


def _priority(finding):
    verified = any(item.get("tool") in {"diff-ast-analyze", "behavior"} for item in finding.evidence_refs)
    return verified, finding.confidence


def merge_findings(findings: Iterable[Finding]) -> List[Finding]:
    """Prefer checked evidence, then confidence per location and canonical rule identity."""
    merged = {}
    for finding in findings:
        key = (
            finding.path, finding.line,
            canonical_identity(finding.rule_id, finding.cwe),
        )
        current = merged.get(key)
        if current is None or _priority(finding) > _priority(current):
            merged[key] = finding
    order = {Severity.CRITICAL: 0, Severity.HIGH: 1, Severity.MEDIUM: 2, Severity.LOW: 3}
    return sorted(merged.values(), key=lambda item: (order[item.severity], item.path, item.line))


def session_candidates(session):
    findings = restore_findings(session["scanner_findings"])
    for bucket in ("worker_results", "revision_results"):
        for result in session.get(bucket, {}).values():
            findings.extend(restore_findings(result.get("findings") or []))
    return merge_findings(findings)


def apply_critic(result, candidates):
    """Treat votes as opinions. Only a unique boolean vote can establish agreement."""
    votes = {}
    raw = result.get("decisions")
    for item in raw if isinstance(raw, list) else ():
        index = item.get("finding_index") if isinstance(item, dict) else None
        if type(index) is int and 0 <= index < len(candidates):
            votes[index] = item if index not in votes else None
    decisions = []
    for index in range(len(candidates)):
        vote = votes.get(index) or {}
        decisions.append({
            "finding_index": index,
            "accepted": vote.get("accepted") is True,
            "objections": vote.get("objections", ["missing or ambiguous critic decision"]),
        })
    return candidates, decisions


def _blocked_caller(finding, analysis):
    """An unreachable site only challenges a claim explicitly relying on that same site."""
    for check in analysis["decisions"]:
        proof = check["witness"]
        anchor, caller = proof["change"], proof["caller"]
        if (check["reason"] != "caller-branch-not-taken" or anchor["side"] != "head"
                or (finding.path, finding.line) != (anchor["path"], anchor["line"])):
            continue
        for site in finding.call_chain:
            if (isinstance(site, dict) and site.get("symbol") == proof["symbol"]
                    and site.get("path") == caller["path"] and site.get("line") == caller["line"]):
                return True
    return False


def resolve(decision, candidates, votes, analysis):
    """Select candidates for the evidence gate, preserving unresolved proposals separately."""
    indices = decision.get("accepted_finding_indices")
    selected = {i for i in indices if type(i) is int} if isinstance(indices, list) else set()
    accepted, resolutions = [], []
    for index, (finding, vote) in enumerate(zip(candidates, votes, strict=True)):
        # A checked scanner observation is independent of both model opinions.
        verified = finding.source == "local-rule-scanner" and any(
            ref.get("tool") == "diff-ast-analyze" and ref.get("rule_id") == finding.rule_id
            and (ref.get("path"), ref.get("line")) == (finding.path, finding.line)
            for ref in finding.evidence_refs
        )
        if verified:
            reason = "independent-scanner"
        elif _blocked_caller(finding, analysis):
            reason = "blocked-caller"
        elif vote is None:
            reason = "interrupted-review"
        elif not vote["accepted"]:
            reason = "contested"
        elif index not in selected:
            reason = "not-selected"
        else:
            reason = "selected"
        eligible = reason in ("independent-scanner", "selected")
        if eligible:
            accepted.append(finding)
        resolutions.append({"finding_index": index, "reason": reason, "sent_to_gate": eligible})
    return accepted, resolutions
