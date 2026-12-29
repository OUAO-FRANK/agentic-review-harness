"""Deterministic checks that a finding is anchored in changed code."""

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
        line = next(
            (item for item in parsed.added_lines
             if item.path == finding.path and item.line == finding.line),
            None,
        )
        return self._verify_line(finding, line)

    def verify_many(
        self, findings: list[Finding], parsed: ParsedDiff,
    ) -> list[VerificationVerdict]:
        """Create one location index for the candidates in this review."""
        if not findings:
            return []
        if len(findings) == 1:
            return [self.verify(findings[0], parsed)]
        lines_by_location: dict[tuple[str, int], ChangedLine] = {}
        for line in parsed.added_lines:
            # The single-finding API uses the first occurrence.
            lines_by_location.setdefault((line.path, line.line), line)
        return [
            self._verify_line(finding, lines_by_location.get((finding.path, finding.line)))
            for finding in findings
        ]

    @staticmethod
    def _verify_line(finding: Finding, line: ChangedLine | None) -> VerificationVerdict:
        if line is None:
            return VerificationVerdict(
                "REJECTED", (), "finding location absent from changed lines",
                "", "evidence-location-missing",
            )
        quoted = finding.evidence.strip()
        exact = bool(quoted and quoted in line.content)
        # A tool id or a claimed edge can guide a search, but neither verifies a quotation.
        if not exact:
            return VerificationVerdict(
                "UNCERTAIN", (), "no reachable supporting evidence found",
                "missing matching changed-line quotation", "weak-evidence",
            )
        evidence = ({"path": line.path, "line": line.line, "content": line.content},)
        return VerificationVerdict("CONFIRMED", evidence, "", "", "changed-line-evidence")
