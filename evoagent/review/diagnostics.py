"""Import an existing CI run, without launching tools from a pull request."""
from hashlib import sha256
from urllib.parse import unquote

from ..diff_parser import parse_unified_diff
from ..finding_identity import canonical_identity
from ..models import Finding, Severity
from .incremental import normalize_sha
from .policy import valid_path


def _label(value, limit=160):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("missing or oversized SARIF field")
    return value.strip()


def import_sarif(data, head_sha, diff):
    head = normalize_sha(head_sha)
    if (not head or not isinstance(data, dict) or data.get("version") != "2.1.0"
            or not isinstance(data.get("runs"), list) or not data["runs"]):
        raise ValueError("SARIF 2.1.0 runs require a pinned head SHA")
    lines = {(line.path, line.line): line.content for line in parse_unified_diff(diff).added_lines}
    records = []
    try:
        for run in data["runs"]:
            tool = _label(run["tool"]["driver"]["name"])
            provenance = run["versionControlProvenance"]
            if len(provenance) != 1 or normalize_sha(provenance[0]["revisionId"]) != head:
                raise ValueError("SARIF revision differs from review head")
            for item in run["results"]:
                if item.get("kind", "fail") != "fail" or item.get("level", "warning") not in ("error", "warning"):
                    continue
                location = item["locations"][0]["physicalLocation"]
                artifact = location["artifactLocation"]
                path = unquote(_label(artifact["uri"], 1024), errors="strict")
                line = location["region"]["startLine"]
                if (not valid_path(path) or "uriBaseId" in artifact or type(line) is not int
                        or (path, line) not in lines):
                    raise ValueError("SARIF location must be a changed line relative to the repository")
                if len(records) >= 1000:
                    raise ValueError("SARIF import exceeds 1000 diagnostics")
                records.append({
                    "tool": tool, "sha": head, "rule_id": _label(item["ruleId"]),
                    "path": path, "line": line, "message": _label(item["message"]["text"], 2000),
                    "evidence": lines[path, line][:400], "level": item.get("level", "warning"),
                })
    except (KeyError, IndexError, AttributeError, TypeError, UnicodeError) as exc:
        raise ValueError("invalid SARIF run or diagnostic") from exc
    return records


def apply_diagnostics(report, records):
    def key(path, line, rule):
        return path, line, canonical_identity(rule, None)

    by_cause = {key(f.path, f.line, f.rule_id): f for f in report.findings if f.gate.get("side") != "base"}
    for item in records:
        cause = key(item["path"], item["line"], item["rule_id"])
        identifier = sha256(repr((item["sha"], item["tool"], cause)).encode()).hexdigest()[:24]
        ref = {"evidence_id": "sarif:" + identifier, "tool": item["tool"], "sha": item["sha"],
               "level": item["level"], "message": item["message"]}
        if cause not in by_cause:
            finding = Finding(
                item["rule_id"], Severity.MEDIUM if item["level"] == "error" else Severity.LOW,
                f"{item['tool']} · {item['rule_id']}", item["message"], item["path"], item["line"],
                item["evidence"], "Resolve the reported diagnostic.", "Re-run the originating CI check.",
                source="ci", gate={"side": "head", "origin": "submitted-sarif"},
            )
            by_cause[cause] = finding
            report.findings.append(finding)
        finding = by_cause[cause]
        if ref not in finding.evidence_refs:
            finding.evidence_refs.append(ref)
        sources = set(finding.gate.get("sources", [finding.source]))
        finding.gate["sources"] = sorted(sources | {"ci"})
    report.execution["diagnostics"] = {"format": "sarif-2.1.0", "count": len(records),
                                       "tools": sorted({d["tool"] for d in records})}
