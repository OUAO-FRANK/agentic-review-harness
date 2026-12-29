import json
import unittest
from pathlib import Path
from copy import deepcopy

from scripts.compare_pro_flash import FLASH_MODEL
from scripts.paired_gate import evaluate


PIN = {"repo": "https://github.com/example/demo", "pr_number": 5, "base": "a" * 40, "head": "b" * 40}
HIT = {"judgment": "hit", "reference": 0, "in_range": True, "reason": "Matches lost items on retry."}
FALSE = {"judgment": "F", "reason": "The null case returns early."}


def run(*comments):
    return {
        "status": "complete", "model": FLASH_MODEL, "ms": 2500, "input_tokens": 1000,
        "output_tokens": 100, "reviewed_sha256": "c" * 64, "raw_count": len(comments),
        "comments": list(comments),
    }


def sample(**overrides):
    return {
        "url": PIN["repo"] + "/pull/5", "base": PIN["base"], "head": PIN["head"],
        "reviewed_sha256": "c" * 64, "references": [0, 3],
        "single": run(HIT, FALSE), "repository": run(HIT, dict(HIT, reference=3, in_range=False)),
        "ocr3": run(), **overrides,
    }


class PairedGateTests(unittest.TestCase):
    def test_new_metrics_keep_zero_comment_precision_undefined_and_show_concentration(self):
        from scripts import paired_gate
        case = sample(repository=dict(run(HIT), manual_review=3, candidates=4, attempts=2, quality="pending"))
        negative = sample(url=PIN["repo"] + "/pull/6", references=[], repository=run())
        results = paired_gate.metrics([case, negative], "repository")
        self.assertEqual(results["precision"], 1.0)
        self.assertEqual(results["publishable_rate"], .25)
        self.assertEqual(results["success_rate"], 2 / 3)
        self.assertEqual(results["manual_review"], 3)
        self.assertEqual(results["pending_prs"], 1)
        self.assertEqual(results["incomplete_prs"], 0)
        self.assertEqual(results["attempts_missing_usage"], 1)
        self.assertEqual(results["per_pr"][0]["quality"], "pending")
        self.assertEqual(results["exact_location_recall"], .5)
        self.assertEqual(results["per_pr"][0]["hits"], 1)
        self.assertIsNone(results["per_pr"][0]["recall_without_pr"])
        self.assertEqual(results["per_pr"][1]["recall_without_pr"], .5)
        self.assertIsNone(paired_gate.metrics([case], "ocr3")["precision"])

    def test_unbound_report_cannot_promote_a_versioned_sample(self):
        frozen = dict(PIN, revision="d" * 40, labels_sha256="e" * 64)
        self.assertFalse(evaluate([frozen], {"per_case": [sample()]})["passed"])

    def test_aggregates_every_pr_including_negative_cases_and_ignores_precomputed_totals(self):
        pins = [PIN, dict(PIN, repo="example/demo", pr_number=6, head="d" * 40)]
        negative = sample(url=PIN["repo"] + "/pull/6", head="d" * 40, references=[],
                          single=run(), repository=run(), ocr3=run(FALSE))
        result = evaluate(pins, {"per_case": [negative, sample()], "paired": {"single": {"hits": 99}}})
        self.assertFalse(result["passed"])
        self.assertIn("Legacy comparison", result["reasons"][0])
        ours = result["arms"]["repository"]
        self.assertEqual((ours["prs"], ours["references"], ours["hits"]), (2, 2, 2))
        self.assertEqual((ours["recall"], ours["exact_location_hits"]), (1.0, 1))
        self.assertEqual((ours["mean_seconds"], ours["estimated_cny"]), (2.5, 0.0078))
        self.assertEqual(result["arms"]["ocr3"]["false_positives"], 1)

    def test_cannot_cherry_pick_pins_or_change_commits(self):
        for pins, cases in (
            ([], []), ([PIN], []), ([PIN], [sample(), sample()]),
            ([PIN, PIN], [sample(), sample()]), ([PIN], [sample(head="f" * 40)]),
            ([PIN], [sample(url=PIN["repo"] + "/pull/2")]),
            ([PIN], [sample(references=[], single=run(), repository=run())]),
        ):
            with self.subTest(pins=pins, cases=cases):
                self.assertFalse(evaluate(pins, {"per_case": cases})["passed"])

    def test_cannot_mix_models_patches_or_drop_unjudged_comments(self):
        missing = sample()
        del missing["ocr3"]
        self.assertFalse(evaluate([PIN], {"per_case": [missing]})["passed"])
        for changes in (
            {"model": "other"}, {"status": "skipped"}, {"reviewed_sha256": "e" * 64},
            {"ms": -1}, {"input_tokens": 0}, {"output_tokens": True}, {"raw_count": 1}, {"comments": None},
        ):
            with self.subTest(changes=changes):
                case = sample(ocr3=dict(run(), **changes))
                self.assertFalse(evaluate([PIN], {"per_case": [case]})["passed"])

    def test_rejects_duplicate_hits_out_of_range_labels_and_unresolved_judgments(self):
        for case in (
            sample(references=[0, 3, 3]), sample(references=[False, 3]),
            sample(repository=run(HIT, HIT)), sample(repository=run(HIT, dict(HIT, reference=42))),
            sample(repository=run(HIT, dict(HIT, reference=True))),
            sample(single=run(dict(HIT, reason=" "))), sample(ocr3=run(dict(FALSE, judgment="pending"))),
            sample(ocr3=run(dict(FALSE, judgment="U"))),
        ):
            with self.subTest(case=case):
                self.assertFalse(evaluate([PIN], {"per_case": [case]})["passed"])

    def test_duplicate_candidate_and_changed_frozen_patch_cannot_pass(self):
        case = sample(repository=run(dict(HIT, candidate=0), dict(HIT, candidate=0, reference=3)))
        self.assertFalse(evaluate([PIN], {"per_case": [case]})["passed"])
        changed = dict(PIN, reviewed_sha256="d" * 64)
        self.assertFalse(evaluate([changed], {"per_case": [sample()]})["passed"])

    def test_strictly_higher_recall_and_no_more_false_comments_than_each_comparator(self):
        for arm in ["single", "ocr3"]:
            with self.subTest(arm=arm):
                tie = sample()
                tie[arm] = deepcopy(tie["repository"])
                result = evaluate([PIN], {"per_case": [tie]})
                self.assertIn(f"Recall did not improve over {arm}", result["reasons"])
                worse = sample(single=run(FALSE), ocr3=run(FALSE))
                worse[arm] = run()
                worse["repository"] = run(HIT, FALSE)
                result = evaluate([PIN], {"per_case": [worse]})
                self.assertIn(f"More false comments than {arm}", result["reasons"])

    def test_duplicate_out_of_scope_and_unlabelled_true_findings_do_not_earn_hits(self):
        case = sample(repository=run(HIT, *(dict(FALSE, judgment=j) for j in ("D", "X", "T"))))
        result = evaluate([PIN], {"per_case": [case]})
        self.assertFalse(result["passed"])
        self.assertEqual(result["arms"]["repository"]["hits"], 1)

    def test_two_archived_batches_are_disjoint_complete_and_recompute_exactly(self):
        root = Path(__file__).resolve().parents[1] / "docs" / "validation"
        seen = set()
        for prefix, size in [("behavior", 12), ("behavior-confirm", 6)]:
            pins = json.loads((root / f"{prefix}-pinned.json").read_bytes())
            report = json.loads((root / f"{prefix}-scored.json").read_bytes())
            self.assertEqual(len(pins), size)
            for pin in pins:
                key = (pin["repo"].lower(), pin["pr_number"])
                self.assertNotIn(key, seen)
                seen.add(key)
                self.assertEqual(len(pin["reviewed_sha256"]), 64)
            score = evaluate(pins, report)
            self.assertEqual(set(score["arms"]), {"single", "repository", "ocr3"})
            self.assertEqual(score, report["gate"])
            self.assertFalse(score["passed"])
