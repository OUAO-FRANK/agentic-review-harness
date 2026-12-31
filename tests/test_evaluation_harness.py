import os
import tempfile
import unittest

from evoagent.evaluation_experiments import load_controlled_pr_cases
from evoagent.evaluation_fixtures import (
    generate_controlled_cases,
    generate_prompt_evolution_cases,
)
from evoagent.evolution import RegressionEvaluator
from evoagent.evolution_proof import load_prompt_evolution_cases
from evoagent.evaluation_harness import (
    dataset_fingerprint,
    load_jsonl,
    one_to_one_match,
    validate_case,
)
from evoagent.models import Finding, Severity


class EndToEndEvaluationTests(unittest.TestCase):
    def test_real_a_and_b_directories_remain_distinct_in_validation_and_scoring(self):
        truth = {"path": "a/x.py", "start_line": 1, "end_line": 1, "cwe": "CWE-95", "severity": "high"}
        expected = [truth]
        predictions = [
            Finding("SEC-EVAL", Severity.HIGH, "title", "explanation", path, 1, "eval(x)", "", "")
            for path in ("x.py", "b/x.py", "a/x.py")
        ]
        match, = one_to_one_match(expected, predictions)
        self.assertEqual(2, match.predicted_index)
        case = {"id": "nested", "repository": "org/app", "pull_request": 1, "split": "validation",
                "diff": "--- a/a/x.py\n+++ b/a/x.py\n@@ -0,0 +1 @@\n+eval(x)\n",
                "expected_findings": expected}
        validate_case(case)
        for path in ("x.py", "b/x.py"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "does not cover"):
                validate_case(dict(case, expected_findings=[dict(truth, path=path)]))

    def test_matching_normalizes_each_predicted_path_once(self):
        class CountedPath(str):
            calls = 0

            def replace(self, *args):
                CountedPath.calls += 1
                return super().replace(*args)

        lines = range(1, 1000, 10)
        expected = [
            {"path": "src/a.py", "start_line": line, "end_line": line, "rule_id": "TOTAL"}
            for line in lines
        ]
        predicted = [
            Finding("TOTAL", Severity.LOW, "Unexpected total", "Expected calculated total",
                    CountedPath("src\\a.py"), line, "", "", "")
            for line in lines
        ]

        matches = one_to_one_match(expected, predicted)

        self.assertEqual(len(lines), len(matches))
        self.assertEqual([(i, i, 0) for i in range(len(lines))], [
            (match.expected_index, match.predicted_index, match.location_distance) for match in matches
        ])
        self.assertEqual(len(lines), CountedPath.calls)

    def test_generated_cases_match_checked_in_corpora(self):
        self.assertEqual(generate_controlled_cases(), load_controlled_pr_cases())
        self.assertEqual(
            generate_prompt_evolution_cases(),
            load_prompt_evolution_cases(),
        )

    def test_generated_dataset_has_repository_level_split_and_expected_counts(self):
        cases = load_controlled_pr_cases()
        self.assertEqual(100, len(cases))
        self.assertEqual(40, sum(bool(item["expected_findings"]) for item in cases))
        self.assertEqual(60, sum(not item["expected_findings"] for item in cases))
        validation_repos = {
            item["repository"] for item in cases if item["split"] == "validation"
        }
        holdout_repos = {
            item["repository"] for item in cases if item["split"] == "holdout"
        }
        self.assertEqual(8, len(validation_repos))
        self.assertEqual(2, len(holdout_repos))
        self.assertFalse(validation_repos & holdout_repos)
        self.assertEqual(
            {"offline-fixture"},
            {item["source"]["kind"] for item in cases},
        )

    def test_one_to_one_matching_counts_duplicate_prediction_once(self):
        expected = [{
            "path": "src/a.py", "start_line": 10, "end_line": 12,
            "cwe": "CWE-95", "severity": "critical",
        }]
        predicted = [
            Finding(
                "SEC-EVAL", Severity.CRITICAL, "a", "long enough explanation",
                "src/a.py", line, "eval(x)", "replace eval safely",
                "add malicious input test", 0.9,
            )
            for line in (10, 11)
        ]
        matches = one_to_one_match(expected, predicted)
        self.assertEqual(1, len(matches))

    def test_one_to_one_matching_uses_explicit_cwe_not_random_rule_id(self):
        expected = [{
            "path": "src/a.py", "start_line": 10, "end_line": 10,
            "cwe": "CWE-95", "severity": "critical",
        }]
        predicted = [Finding(
            "MODEL-GENERATED-LABEL", Severity.CRITICAL, "a",
            "long enough explanation", "src/a.py", 10, "eval(x)",
            "replace eval safely", "add malicious input test", 0.9,
            cwe="CWE-95",
        )]
        self.assertEqual(1, len(one_to_one_match(expected, predicted)))

    def test_one_to_one_matching_rejects_unknown_rule_without_cwe(self):
        expected = [{
            "path": "src/a.py", "start_line": 10, "end_line": 10,
            "cwe": "CWE-95", "severity": "critical",
        }]
        predicted = [Finding(
            "MODEL-GENERATED-LABEL", Severity.CRITICAL, "a",
            "long enough explanation", "src/a.py", 10, "eval(x)",
            "replace eval safely", "add malicious input test", 0.9,
        )]
        self.assertEqual([], one_to_one_match(expected, predicted))

    def test_prompt_replay_accepts_model_label_when_cwe_is_canonical(self):
        case = {
            "name": "canonical-cwe",
            "diff": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n",
            "expected": [{
                "path": "a.py", "line": 1, "rule_id": "SEC-EVAL",
                "min_severity": "high",
            }],
        }

        class Reviewer:
            name = "test"

            def review(self, _diff, parsed):
                line = parsed.added_lines[0]
                return [Finding(
                    "MODEL-LABEL", Severity.CRITICAL, "x", "x",
                    line.path, line.line, line.content, "fix", "test", 0.9,
                    cwe="CWE-95",
                )]

        report = RegressionEvaluator(lambda _prompt: Reviewer()).run("p", [case])
        self.assertEqual(1, report["case_results"][0]["tp"])

    def test_dataset_round_trip_has_stable_fingerprint(self):
        cases = load_controlled_pr_cases()
        handle, path = tempfile.mkstemp(suffix=".jsonl")
        os.close(handle)
        try:
            import json
            with open(path, "w", encoding="utf-8") as output:
                for case in cases:
                    output.write(json.dumps(case, ensure_ascii=False) + "\n")
            loaded = load_jsonl(path)
            self.assertEqual(dataset_fingerprint(cases), dataset_fingerprint(loaded))
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
