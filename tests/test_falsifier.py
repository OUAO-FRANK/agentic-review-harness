import unittest

from evoagent.diff_parser import ParsedDiff, parse_unified_diff
from evoagent.models import ChangedLine, Finding, Severity
from evoagent.review.falsifier import EvidenceFalsifier

DIFF = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+validate(user)\n"


class EvidenceFalsifierTests(unittest.TestCase):
    def test_confirms_changed_line_and_returns_structured_verdict(self):
        finding = Finding(
            "AUTH", Severity.HIGH, "Authorization bypass", "Missing authorization",
            "app.py", 1, "validate(user)", "", "", confidence=0.9,
        )
        verdict = EvidenceFalsifier().verify(finding, parse_unified_diff(DIFF))
        self.assertEqual("CONFIRMED", verdict.status)
        self.assertEqual("app.py", verdict.supporting_evidence[0]["path"])

    def test_rejects_finding_outside_the_diff(self):
        finding = Finding(
            "AUTH", Severity.HIGH, "Authorization bypass", "Missing authorization",
            "app.py", 9, "validate(user)", "", "", confidence=0.9,
        )
        verdict = EvidenceFalsifier().verify(finding, parse_unified_diff(DIFF))
        self.assertEqual("REJECTED", verdict.status)
        self.assertEqual("evidence-location-missing", verdict.reason)

    def test_unverified_mitigation_label_is_not_an_independent_counterexample(self):
        finding = Finding(
            "AUTH", Severity.HIGH, "Authorization bypass", "Missing authorization",
            "app.py", 1, "validate(user)", "", "", confidence=0.9,
        )
        verdict = EvidenceFalsifier().verify(
            finding, parse_unified_diff(DIFF), counterexamples=["existing-mitigation"]
        )
        self.assertEqual("UNCERTAIN", verdict.status)
        self.assertEqual("unverified-counterexample", verdict.reason)

    def test_batch_matches_single_verdicts_and_keeps_first_added_line(self):
        parsed = ParsedDiff(["app.py"], [
            ChangedLine("app.py", 1, "rate = 1"),
            ChangedLine("app.py", 1, "rate = 2"),
        ])
        findings = [
            Finding("RATE", Severity.LOW, "Incorrect rate", "Expected a different rate",
                    "app.py", line, evidence, "", "")
            for line, evidence in [(1, "rate = 1"), (1, "rate = 2"), (2, "rate = 1")]
        ]
        verifier = EvidenceFalsifier()
        verdicts = verifier.verify_many(findings, parsed)
        self.assertEqual([verifier.verify(finding, parsed) for finding in findings], verdicts)
        self.assertEqual(["CONFIRMED", "UNCERTAIN", "REJECTED"], [item.status for item in verdicts])


if __name__ == "__main__":
    unittest.main()
