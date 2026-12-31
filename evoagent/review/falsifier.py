"""Deterministic checks that a finding is anchored in changed code."""

import re
from dataclasses import dataclass

from ..diff_parser import ParsedDiff
from ..models import ChangedLine, Finding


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
        if counterexamples:
            return VerificationVerdict(
                "UNCERTAIN", (), "counterexample needs independent verification",
                "a label alone cannot identify an effective guard", "unverified-counterexample",
            )
        return self.verify_many([finding], parsed)[0]

    def verify_many(
        self, findings: list[Finding], parsed: ParsedDiff,
    ) -> list[VerificationVerdict]:
        """Create one location index for the candidates in this review."""
        if not findings:
            return []
        lines_by_location: dict[tuple[str, int], ChangedLine] = {}
        for line in parsed.added_lines:
            lines_by_location.setdefault((line.path, line.line), line)
        return [self._verify_quote(finding, lines_by_location) for finding in findings]

    @staticmethod
    def _verify_quote(finding: Finding, locations: dict[tuple[str, int], ChangedLine]) -> VerificationVerdict:
        if (finding.path, finding.line) not in locations:
            return VerificationVerdict(
                "REJECTED", (), "finding location absent from changed lines",
                "", "evidence-location-missing",
            )
        quoted = finding.evidence.strip()
        parts = quoted.splitlines()
        # Keep expressions such as price(item) or x / y within a longer line.
        # Multi-line quotations must match every consecutive added row in full.
        excerpt = len(parts) == 1 and re.search(r"\w\W+\w|\w\s*\(\s*\)", quoted)
        evidence = []
        for offset, part in enumerate(parts):
            line = locations.get((finding.path, finding.line + offset))
            if line is None:
                break
            if part.strip() != line.content.strip() and not (excerpt and quoted in line.content):
                break
            evidence.append({"path": line.path, "line": line.line, "content": line.content})
        if not re.search(r"\w", quoted) or len(evidence) != len(parts):
            return VerificationVerdict(
                "UNCERTAIN", (), "no reachable supporting evidence found",
                "missing matching changed-line quotation", "weak-evidence",
            )
        return VerificationVerdict("CONFIRMED", tuple(evidence), "", "", "changed-line-evidence")
