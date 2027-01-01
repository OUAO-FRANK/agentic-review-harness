import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from evoagent.review.verification import retained_comments, verify_comments
from evoagent.telemetry import ExecutionLedger

DIFF = """--- a/a.py
+++ b/a.py
@@ -37,2 +37,3 @@
-old
+value = next(items)
 keep
+return value
--- a/b.py
+++ b/b.py
@@ -1 +15 @@
-old
+value = next(items)
"""


class Fake:
    def __init__(self, reply):
        self.reply = reply

    def complete_json(self, role, system, user, ledger, max_tokens):
        if "reference_index" in user or "NEVER_SEND" in user:
            raise AssertionError("Leaked a scoring annotation")
        return self.reply


def check_comments(client, diff, proposals, ledger):
    return retained_comments(proposals, verify_comments(client, diff, proposals, ledger))


class EvidenceReviewTests(unittest.TestCase):
    def setUp(self):
        self.comment = {"path": "a.py", "line": 37, "title": "Iterator may be empty",
                        "explanation": "next raises if the iterator is empty.", "reference_index": 51}
        self.no = {"index": 0, "verdict": "contradicted", "reason": "Empty input returns before next()",
                   "quote": "if not items: return 0"}

    def test_missing_uncertain_or_malformed_votes_cannot_discard_a_comment(self):
        for votes in [[], [None], [dict(self.no, verdict="unproven")], [self.no],
                      [dict(self.no, index=False)], [dict(self.no, quote="value = next(items)")],
                      [dict(self.no, reason="")], [dict(self.no, verdict="supported"), self.no]]:
            with self.subTest(votes=votes):
                self.assertEqual([self.comment], check_comments(
                    Fake({"decisions": votes}), DIFF, [self.comment], ExecutionLedger("agentic")
                ))

    def test_uncertainty_preserves_the_duplicate_registration_regression(self):
        comment = dict(self.comment, title="Repeated registration",
                       explanation="Two aliases for the same class append that class twice.")
        client = Fake({"decisions": [{
            "index": 0, "verdict": "unproven", "reason": "Only performance overhead"
        }]})
        diff = DIFF.replace("value = next(items)", "handlers[key].append(facade)")
        self.assertEqual([comment], check_comments(client, diff, [comment], ExecutionLedger("agentic")))

    def test_errors_do_not_discard_proposals_and_empty_batches_skip_inference(self):
        class Unavailable:
            calls = 0

            def complete_json(self, *args, **kwargs):
                self.calls += 1
                raise RuntimeError("private service detail")

        model = Unavailable()
        self.assertEqual([], verify_comments(model, DIFF, [], ExecutionLedger("agentic")))
        result = verify_comments(model, DIFF, [self.comment], ExecutionLedger("agentic"))
        self.assertEqual(1, model.calls)
        self.assertEqual([self.comment], retained_comments([self.comment], result))
        self.assertNotIn("private service detail", str(result))

    def test_context_can_refute_a_claim_but_deleted_code_and_ambiguous_quotes_cannot(self):
        for added, keep in ((" if not items: return 0", False), ("-if not items: return 0", True),
                            ("+if not items: return 0\n+if not items: return 0", True)):
            with self.subTest(prefix=added[:1]):
                patch = DIFF.replace(" keep", added)
                vote = {"decisions": [self.no]}
                self.assertEqual([self.comment] if keep else [],
                                 check_comments(Fake(vote), patch, [self.comment], ExecutionLedger("agentic")))

    def test_only_exact_counterevidence_in_the_correct_file_can_remove(self):
        patch = DIFF.replace("+value = next(items)", "+if not items: return 0\n+value = next(items)", 1)
        patch = patch.replace("+37,3", "+37,4")
        self.comment["line"] = 38
        self.assertEqual([], check_comments(
            Fake({"decisions": [self.no]}), patch, [self.comment], ExecutionLedger("agentic")
        ))
        other = dict(self.comment, path="b.py", line=15)
        self.assertEqual([other], check_comments(
            Fake({"decisions": [self.no]}), patch, [other], ExecutionLedger("agentic")
        ))


class PairedRunTests(unittest.TestCase):
    def setUp(self):
        self.deployment = {
            "DIFFLEDGER_BENCHMARK_API_KEY": "fixture-key", "DIFFLEDGER_BENCHMARK_BASE_URL": "https://api.example.org/v1",
            "DIFFLEDGER_BENCHMARK_PRO_MODEL": "pro-test", "DIFFLEDGER_BENCHMARK_FLASH_MODEL": "flash-test",
        }

    def test_reuses_pro_and_sends_no_gold_to_either_role(self):
        from scripts.compare_pro_flash import review_once, score_both

        class Metered(Fake):
            def __init__(self, response):
                super().__init__(response)
                self.calls = 0

            def complete_json(self, role, system, user, ledger, max_tokens):
                self.calls += 1
                ledger.record_model(role, "fixture", role, {"prompt_tokens": 11, "completion_tokens": 5}, 3)
                return super().complete_json(role, system, user, ledger, max_tokens)

        sample = {"id": "test", "repository": "a/b", "pull_request": 7, "diff": DIFF,
                  "base_url": "https://NEVER_SEND.example.org", "model": "NEVER_SEND",
                  "expected_findings": [{"path": "a.py", "start_line": 37, "end_line": 37, "label": "NEVER_SEND"}],
                  "source": {"label_indices": [8]}}
        pro = Metered({"findings": [
            {"path": "a.py", "line": 37, "title": "Empty", "explanation": "No default."},
            {"path": "b.py", "line": 15, "title": "Second", "explanation": "Unsupported."},
        ]})
        flash = Metered({"decisions": [{"index": 0, "verdict": "unproven", "reason": "Missing caller"}]})
        result = review_once(sample, pro, flash)
        scores = score_both(sample, result)
        self.assertEqual((1, 1), (pro.calls, flash.calls))
        self.assertEqual(scores["pro"], scores["pro_flash"])
        self.assertEqual([{"candidate": 0, "reference": 8}], scores["pro"]["matches"])
        self.assertEqual(1, scores["pro"]["unmatched"])

    def test_protocol_stays_paired_when_pro_returns_no_findings(self):
        from scripts.compare_pro_flash import review_once

        class NoFindings:
            def complete_json(self, role, system, user, ledger, max_tokens):
                ledger.record_model(role, "mock", role, {"prompt_tokens": 5, "completion_tokens": 2}, 1)
                return {"findings": []}

        row = review_once({"id": "one", "repository": "a/b", "pull_request": 7, "diff": DIFF},
                          NoFindings(), None)
        self.assertEqual((1, [], [], 0), (len(row["pro"]), row["flash"], row["decisions"], row["flash_ms"]))

    def test_new_cases_are_repo_disjoint_and_published_counts_reconcile(self):
        from scripts.compare_pro_flash import CONFIRMATION, INDEX

        manifest = json.loads(CONFIRMATION.read_bytes())
        seen = set()
        for src in (INDEX, INDEX.with_name("reviewbench_pro_flash.json"), CONFIRMATION):
            pinned = json.loads(src.read_bytes())
            self.assertEqual(manifest["revision"], pinned["revision"])
            for key, hashes in pinned["samples"].items():
                repo = key.rsplit("_", 1)[0].lower()
                if src != INDEX:
                    self.assertNotIn(repo, seen)
                seen.add(repo)
                for digest in hashes.values():
                    self.assertRegex(digest, r"^[a-f0-9]{64}$")

        path = Path(__file__).resolve().parents[1] / "docs/validation/pro-flash-paired.json"
        data = json.loads(path.read_bytes())
        self.assertEqual({"pro": "DeepSeek V4 Pro", "flash": "DeepSeek V4 Flash"}, data["models"])
        self.assertEqual({"pro": [9, 27], "flash": [3, 9]}, data["rates_cny_per_million"])
        self.assertEqual(list(manifest["samples"]), [row["id"] for row in data["cases"]])
        for name, totals in data["summary"].items():
            plus = name == "pro_flash"
            counts = {"reference": 0, "confirmed_false": 0, "unresolved": 0}
            times, hits = [], 0
            for row in data["cases"]:
                times.append(row["pro"]["ms"] + (row["flash"]["ms"] if plus else 0))
                hits += row["comparison"][name]["position_hits"]
                for comment in row["comments"]:
                    if plus and comment["verdict"] == "contradicted":
                        self.assertIsNotNone(comment["evidence_line"])
                        self.assertNotEqual(comment["line"], comment["evidence_line"])
                        self.assertNotEqual("reference", comment["audit"])
                        continue
                    counts[comment["audit"]] += 1
            self.assertEqual(totals["location_hits"], hits)
            self.assertEqual(totals["audit"], counts)
            self.assertEqual(totals["comments"], sum(counts.values()))
            self.assertEqual(totals["ms"], sum(times))

    def test_paired_clients_use_only_the_process_deployment(self):
        from scripts.compare_pro_flash import _clients_from_env

        env = dict(self.deployment, EVOAGENT_LLM_BASE_URL="https://other.example.org", EVOAGENT_LLM_MODEL="other")
        with patch.object(os, "environ", env):
            pro, flash = _clients_from_env()
        self.assertEqual(("pro-test", "flash-test"), (pro.model, flash.model))
        for client in (pro, flash):
            self.assertEqual("https://api.example.org/v1", client.base_url)
            self.assertEqual("fixture-key", client.api_key)

    def test_paired_clients_require_both_models_and_safe_https(self):
        from scripts import compare_pro_flash

        invalid = [{k: v for k, v in self.deployment.items() if k != field} for field in self.deployment]
        invalid.extend(dict(self.deployment, DIFFLEDGER_BENCHMARK_BASE_URL=url) for url in (
            "http://api.example.org", "https://user:password@api.example.org",
            "https://api.example.org/?key=test", "https://api.example.org/#fragment",
        ))
        invalid.extend(dict(self.deployment, **{field: " "}) for field in self.deployment)
        argv = ["compare_pro_flash", "--cache", "unused", "--output", "unused.jsonl"]
        for i, env in enumerate(invalid):
            with (self.subTest(case=i), patch.object(os, "environ", env), patch("sys.argv", argv),
                  patch("sys.stderr", new_callable=io.StringIO) as error,
                  patch.object(compare_pro_flash, "load_pilot", side_effect=AssertionError("Fetched PRs"))):
                with self.assertRaises(SystemExit) as exit_info:
                    compare_pro_flash.main()
                self.assertEqual(2, exit_info.exception.code)
                self.assertIn("DIFFLEDGER_BENCHMARK_", error.getvalue())
                self.assertNotIn("fixture-key", error.getvalue())
                self.assertNotIn("password", error.getvalue())
