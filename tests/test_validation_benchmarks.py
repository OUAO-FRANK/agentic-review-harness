import json
import unittest
from pathlib import Path

from scripts.benchmark_delivery import delivery_metrics
from scripts.benchmark_public_reviews import INDEX, build_case, checked_bytes, summarize


class DeliveryTests(unittest.TestCase):
    def test_uses_enqueue_to_receipt_times_without_hiding_tails(self):
        sent = {n: 1000000 * n for n in range(1, 21)}
        receipts = {n: [2 * start] for n, start in sent.items()}
        result = delivery_metrics(sent, receipts)
        self.assertEqual(19, result["p95_ms"])
        self.assertEqual(20, result["max_ms"])
        self.assertEqual(20, result["published"])

    def test_duplicate_missing_or_impossible_receipts_invalidate_measurements(self):
        for receipts in ({1: [10, 11]}, {}, {1: [8]}, {1: [10], 2: [12]}):
            with self.subTest(receipts=receipts), self.assertRaises(ValueError):
                delivery_metrics({1: 9}, receipts)


class PublicReviewTests(unittest.TestCase):
    def test_reference_requires_verifiable_changed_lines_and_scoped_labels(self):
        finding = {"file": "app.py", "start_line": 1, "end_line": 1, "category": "correctness",
                   "tp_fp": "tp", "severity": "medium", "scope": "introduced-by-pr"}
        record = {
            "pr_key": "org_repo_5-bbbbbbbb",
            "pr": {"repo": "https://github.com/org/repo", "pr_number": 5,
                   "base": "a" * 40, "head": "b" * 40},
            "findings": [finding, dict(finding, tp_fp="fp"), dict(finding, scope="pre-existing"),
                         dict(finding, category="documentation"), dict(finding, start_line=2, end_line=3)],
        }
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"
        case = build_case(record, diff, "c" * 40)
        self.assertEqual(1, len(case["expected_findings"]))
        self.assertEqual([0], case["source"]["label_indices"])
        self.assertEqual("b" * 40, case["source"]["head_sha"])
        with self.assertRaises(ValueError):
            build_case(record, diff.replace("app.py", "else.py"), "c" * 40)

    def test_published_arm_totals_can_be_reconstructed_from_pinned_prs(self):
        data = json.loads((Path(__file__).resolve().parents[1] / "docs/validation/pilot-results.json").read_bytes())
        indexed = json.loads(INDEX.read_bytes())
        self.assertEqual(set(indexed["samples"]), set(data["by_pr"]))
        for name, result in data["summary"].items():
            rows = [dict(item["results"][name], execution_success=True) for item in data["by_pr"].values()]
            self.assertEqual({**summarize(rows, None), "calls": sum(row["llm_calls"] for row in rows)}, result)
        for entry in data["by_pr"].values():
            self.assertIn(indexed["revision"], entry["source"]["label_reference"])
            self.assertEqual({len(entry["source"]["label_indices"])},
                             {row["tp"] + row["fn"] for row in entry["results"].values()})

    def test_public_pilot_is_pinned_and_does_not_carry_heldout_scores(self):
        index = json.loads(INDEX.read_bytes())
        self.assertRegex(index["revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(12, len(index["samples"]))
        for entry in index["samples"].values():
            self.assertEqual({"labels_sha256", "diff_sha256"}, set(entry))
            for digest in entry.values():
                self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_mismatched_snapshot_fails_before_scoring(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            checked_bytes(b"drift", "a" * 64)

    def test_percentile_and_unpriced_usage_are_explicit(self):
        rows = [dict(tp=0, fp=1, fn=1, latency_ms=n, execution_success=True, input_tokens=5, output_tokens=5)
                for n in range(1, 21)]
        result = summarize(rows, None)
        self.assertEqual(19, result["p95_ms"])
        self.assertIsNone(result["estimated_usd_per_pr"])
        self.assertEqual(0, result["location_recall"])
        self.assertEqual(0, result["location_precision"])
        self.assertIsNone(summarize([dict(rows[0], fp=0)], None)["location_precision"])
        self.assertEqual(0.000015, summarize(rows, (1, 2))["estimated_usd_per_pr"])
        for rates in [(-1, 0), (float("nan"), 1), (0, float("inf"))]:
            with self.subTest(rates=rates), self.assertRaises(ValueError):
                summarize(rows, rates)
        rows[0]["execution_success"] = False
        with self.assertRaisesRegex(ValueError, "incomplete"):
            summarize(rows, None)
