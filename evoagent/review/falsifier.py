"""Deterministic checks that a finding is anchored in changed code."""

from dataclasses import dataclass

from ..diff_parser import ParsedDiff
from ..models import Finding


@dataclass(frozen=True)
class VerificationVerdict:
    status: str
    supporting_evidence: tuple[dict, ...]
    attempted_counterexample: str
    uncertainty: str
    reason: str


class EvidenceFalsifier:
    def verify(
        self, finding: Finding, parsed: ParsedDiff, counterexamples=(),
    ) -> VerificationVerdict:
        if "existing-mitigation" in counterexamples:
            return VerificationVerdict(
                "REJECTED", (), "existing mitigation reported",
                "", "existing-mitigation",
            )
        line = next(
            (item for item in parsed.added_lines
             if item.path == finding.path and item.line == finding.line),
            None,
        )
        if line is None:
            return VerificationVerdict(
                "REJECTED", (), "finding location absent from changed lines",
                "", "evidence-location-missing",
            )
        exact = bool(finding.evidence.strip() and finding.evidence.strip() in line.content)
        reachable = any(
            isinstance(item, dict) and item.get("path") and item.get("line")
            for item in finding.call_chain
        )
        if not exact and not reachable and not finding.evidence_refs:
            return VerificationVerdict(
                "UNCERTAIN", (), "no reachable supporting evidence found",
                "finding lacks code evidence or a call chain", "weak-evidence",
            )
        evidence = ({"path": line.path, "line": line.line, "content": line.content},)
        return VerificationVerdict("CONFIRMED", evidence, "", "", "changed-line-evidence")
