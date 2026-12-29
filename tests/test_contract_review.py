import json
import unittest
from unittest.mock import Mock, patch

from evoagent.review.recall import review_contracts

PATCH = """--- a/service
+++ b/service
@@ -4 +4,2 @@
-return old()
+++ count
+return count
--- a/caller
+++ b/caller
@@ -1 +1 @@
-old()
+use()
"""
DRAFT = dict(anchor="A2", title="Wrong count", trigger="Start at zero", effect="Returns one",
             test="assert count == 0", confidence=0.92)
YES = dict(index=0, verdict="supported", quote="return count", reason="First call increments before returning.")


class ContractReviewTests(unittest.TestCase):
    def test_added_anchor_is_bound_to_source_and_checked_against_entire_patch(self):
        chat = Mock()
        chat.complete_json.side_effect = [{"findings": [DRAFT]}, {"findings": []}, {"decisions": [YES]}]
        findings, trace = review_contracts(PATCH, chat, None)
        self.assertEqual([(f.path, f.line, f.evidence) for f in findings], [("service", 5, "return count")])
        self.assertIn("Start at zero", findings[0].explanation)
        self.assertIn("A1 +++ count", chat.complete_json.call_args_list[0].args[2])
        self.assertIn("+use()", json.loads(chat.complete_json.call_args.args[2])["diff"])
        self.assertEqual(trace["decisions"][0]["verdict"], "supported")

    def test_unknown_anchors_and_incomplete_claims_are_rejected_before_verification(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [dict(DRAFT, anchor="A4"), dict(DRAFT, effect=""), None, DRAFT]},
            {"findings": []},
            {"decisions": [dict(YES, quote="return other")]},
        ]
        findings, trace = review_contracts(PATCH, chat, None)
        self.assertEqual(findings, [])
        self.assertEqual(len(trace["invalid"]), 3)
        self.assertEqual(trace["decisions"][0]["verdict"], "unproven")

    def test_missing_ambiguous_or_negative_votes_never_promote_drafts(self):
        for votes in ([], [YES, YES], [dict(YES, verdict="unproven")], [dict(YES, reason="")]):
            with self.subTest(votes=votes):
                chat = Mock()
                chat.complete_json.side_effect = [{"findings": [DRAFT]}, {"findings": []}, {"decisions": votes}, {"decisions": []}]
                findings, trace = review_contracts(PATCH, chat, None)
                self.assertEqual(findings, [])
                self.assertEqual(len(trace["drafts"]), 1)

    def test_deleted_only_no_model_and_failure_is_not_clean(self):
        chat = Mock()
        self.assertEqual(review_contracts("--- a/a\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n", chat, None)[0], [])
        chat.complete_json.assert_not_called()
        chat.complete_json.return_value = {}
        with self.assertRaises(ValueError):
            review_contracts(PATCH, chat, None)

    def test_historical_comparison_requires_explicit_pro_opt_in(self):
        from scripts import compare_pro_flash
        with patch("sys.argv", ["compare_pro_flash", "--cache", "cache", "--output", "result.jsonl"]), \
                patch("argparse.ArgumentParser.error", side_effect=ValueError) as error:
            with self.assertRaises(ValueError):
                compare_pro_flash.main()
        self.assertIn("--allow-pro", error.call_args.args[0])

    def test_cross_file_draft_must_pass_evidence_gate_with_real_ast(self):
        from evoagent.telemetry import ExecutionLedger

        chat = Mock()
        proposal = dict(DRAFT, anchor="A3", severity="high", fix="Restore the argument")
        for suffix, accepted in ((".py", 1), (".txt", 0)):
            with self.subTest(suffix=suffix):
                chat.complete_json.side_effect = [
                    {"findings": []}, {"findings": [proposal]}, {"decisions": [dict(YES, quote="use()")]},
                ]
                results, trace = review_contracts(PATCH.replace("b/caller", "b/caller" + suffix),
                                                  chat, ExecutionLedger("agentic"))
                self.assertEqual(len(results), accepted)
                if accepted:
                    self.assertEqual(results[0].evidence_refs[0]["tool"], "diff-ast-analyze")
                else:
                    self.assertEqual(len(trace["rejected"]), 1)

    def test_flash_runner_shares_only_public_data_and_surfaces_failed_calls(self):
        from scripts.compare_flash_recall import FLASH_MODEL, review

        chat = Mock()
        case = dict(id="example", repository="org/project", pull_request=12, diff=PATCH,
                    expected_findings=[], source={"label_indices": [], "sentinel": "DO_NOT_SEND"})

        def answer(role, system, user, ledger, max_tokens):
            self.assertNotIn("DO_NOT_SEND", user)
            self.assertNotIn("expected_findings", user)
            ledger.record_model(role, "deepseek", FLASH_MODEL, {"prompt_tokens": 50, "completion_tokens": 8},
                                10, True)
            return {"findings": []}

        chat.complete_json.side_effect = answer
        for arm, calls in (("single", 1), ("contracts", 2)):
            row = review(case, chat, arm)
            self.assertEqual(len(row["usage"]), calls)
            self.assertEqual(row["positions"], [])

        chat.complete_json.side_effect = [{"findings": []}, {"findings": []}]
        with self.assertRaisesRegex(ValueError, "Incomplete Flash"):
            review(case, chat, "contracts")

    def test_replay_outage_is_not_scored_as_zero_defects(self):
        chat = Mock()
        chat.complete_json.side_effect = [{"findings": [DRAFT]}, {"findings": []}, OSError("timeout")]
        with self.assertRaises(OSError):
            review_contracts(PATCH, chat, None)

    def test_same_line_claim_from_both_reviewers_reaches_replay_once(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [DRAFT]},
            {"findings": [dict(DRAFT, title="Another wording", confidence=0.64)]},
            {"decisions": [YES]},
        ]
        findings, trace = review_contracts(PATCH, chat, None)
        self.assertEqual(len(trace["drafts"]), 1)
        self.assertEqual(len(json.loads(chat.complete_json.call_args.args[2])["proposals"]), 1)
        self.assertEqual([x.title for x in findings], [DRAFT["title"]])
        self.assertEqual(trace["duplicates"], 1)

    def test_draft_with_no_structural_evidence_remains_in_manual_queue(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [dict(DRAFT, severity="high")]}, {"findings": []},
            {"decisions": [YES]},
        ]
        findings, trace = review_contracts(PATCH, chat, None)
        self.assertEqual(findings, [])
        self.assertEqual(trace["manual_review"][0]["index"], 0)
        self.assertIn("evidence gate", trace["manual_review"][0]["reasons"][0])

    def test_no_vote_is_not_counted_as_refutation(self):
        chat = Mock()
        chat.complete_json.side_effect = [{"findings": [DRAFT]}, {"findings": []}, {"decisions": []}]
        findings, trace = review_contracts(PATCH, chat, None)
        self.assertEqual(findings, [])
        self.assertEqual(trace["manual_review"][0]["index"], 0)
        self.assertIn("unique", trace["manual_review"][0]["reasons"][0])

    def test_replay_batches_keep_original_indices_and_do_not_publish_missing_votes(self):
        lines = [f"value_{i} = read_value({i})" for i in range(1, 13)]
        diff = "--- a/shared.py\n+++ b/shared.py\n@@ -0,0 +1,12 @@\n"
        diff += "".join("+" + line + "\n" for line in lines)
        drafts = [dict(DRAFT, anchor=f"A{i}") for i in range(1, 13)]
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": drafts[:6]}, {"findings": drafts[6:]},
            {"decisions": []},
            {"decisions": [dict(YES, index=1, quote=lines[-1])]},
        ]
        results, trace = review_contracts(diff, chat, None)
        self.assertEqual([decision["index"] for decision in trace["decisions"]], list(range(12)))
        self.assertEqual([item.line for item in results], [12])
        self.assertEqual([item["index"] for item in trace["manual_review"]], list(range(11)))

    def test_uncovered_sites_keep_global_anchors_even_in_a_covered_file(self):
        from evoagent.review.recall import _uncovered
        from evoagent.diff_parser import parse_unified_diff

        lines = ["let first = load();"] + [""] * 9 + ["return render(first);"]
        diff = "--- a/page.js\n+++ b/page.js\n@@ -0,0 +1,11 @@\n"
        diff += "".join("+" + line + "\n" for line in lines)
        anchors = {f"A{i}": line for i, line in enumerate(parse_unified_diff(diff).added_lines, 1)}
        gaps = _uncovered(anchors, [{"anchor": "A1"}])
        self.assertEqual(list(gaps), ["A11"])
        self.assertEqual(_uncovered(anchors, [{"anchor": "A11"}, {"anchor": "A1"}]), {})

    def test_id_recovers_missing_quote_but_cannot_override_a_conflicting_quote(self):
        from evoagent.review.recall import _replay

        proposal = dict(anchor="A2", evidence="return count")
        for quote, expected in [("", "supported"), ("first()", "unproven"), ("return count", "supported")]:
            with self.subTest(quote=quote):
                chat = Mock()
                chat.complete_json.return_value = {"decisions": [dict(YES, anchor="A2", quote=quote)]}
                vote = _replay(chat, PATCH, [proposal], None)[0]
                self.assertEqual(vote["verdict"], expected)

    def test_gap_pass_shows_only_eligible_anchor_ids_but_keeps_the_guard(self):
        from evoagent.review.recall import _coverage_patch

        numbered = "+++ b/sample.py\nA1 +if ready():\nA2 +    consume()\n-A2 +old\n A1 +keep_context"
        visible = _coverage_patch(numbered, {"A2": object()})
        self.assertEqual(visible, numbered.replace("A1 +if", "+if"))

    def test_independent_vote_cannot_reuse_its_anchor_through_an_alias(self):
        from evoagent.review.recall import _challenge
        from evoagent.diff_parser import parse_unified_diff

        anchors = {f"A{i}": row for i, row in enumerate(parse_unified_diff(PATCH).added_lines, 1)}
        draft = dict(path="service", line=5, anchor="A2", evidence="return count")
        chat = Mock()
        chat.complete_json.return_value = {"decisions": [
            dict(index=0, verdict="supported", reason="Guard confirmed", source="S3")
        ]}
        votes = [dict(index=0, verdict="supported")]
        _challenge(chat, anchors, [draft], votes, None, [{"path": "service", "line": 5, "text": "return forged_count"}])
        self.assertEqual(votes[0]["verdict"], "unproven")

    def test_independent_countercheck_requires_real_disjoint_evidence(self):
        from evoagent.review.recall import _challenge
        from evoagent.diff_parser import parse_unified_diff

        parsed = parse_unified_diff(PATCH)
        anchors = {f"A{i}": line for i, line in enumerate(parsed.added_lines, 1)}
        draft = dict(path="service", line=5, anchor="A2", evidence="return count",
                     title="Wrong count", explanation="Returns one instead of zero", test="assert count == 0")
        for reference, verdict, expected in [
            ("A1", "contradicted", "contradicted"), ("A1", "supported", "supported"),
            ("A2", "supported", "unproven"), ("A999", "contradicted", "unproven"),
            ("A1", "unproven", "unproven"),
        ]:
            with self.subTest(reference=reference, verdict=verdict):
                chat = Mock()
                chat.complete_json.return_value = {"decisions": [
                    dict(index=0, verdict=verdict, reason="Read the increment before returning.", source=reference)
                ]}
                votes = [dict(index=0, verdict="supported", reason="Anchor confirmed")]
                _challenge(chat, anchors, [draft], votes, None, [])
                self.assertEqual(votes[0]["verdict"], expected)
                self.assertIn("A1", chat.complete_json.call_args.args[2])
                self.assertNotIn("Anchor confirmed", chat.complete_json.call_args.args[2])

    def test_countercheck_fetches_a_guard_outside_the_patch_and_caller_in_a_tracked_file(self):
        import tempfile
        import subprocess
        from pathlib import Path
        from evoagent.review.context import challenge_context
        from evoagent.review.types import ChangeSet

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "service.py").write_text("def consume_total(total):\n    if total <= 0: return 0\n"
                                             "    return 100 / total\n")
            (root / "page.py").write_text("print(consume_total(total))\n")
            (root / "local.py").write_text("do_not_include(consume_total(1))")
            subprocess.run(["git", "init", "-q", folder], check=True)
            subprocess.run(["git", "-C", folder, "add", "--", "service.py", "page.py"], check=True)
            diff = "--- a/service.py\n+++ b/service.py\n@@ -3 +3 @@\n-    return 0\n+    return 100 / total\n"
            change = ChangeSet.from_diff(diff, "0" * 40, "0" * 40)
            excerpts = challenge_context(root, change, [dict(path="service.py", line=3)])
            payload = json.dumps(excerpts)
            self.assertIn("if total <= 0", payload)
            self.assertIn("print(consume_total(total))", payload)
            self.assertNotIn("do_not_include", payload)

    def test_real_checkout_supplies_unchanged_caller_and_tests_without_comment_anchors(self):
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "count.py").write_text("def get_count():\n    return 1\n")
            (root / "caller.py").write_text("value = get_count() + 1\n")
            (root / "test_count.py").write_text("assert get_count() == 1\n")
            (root / "unrelated.py").write_text("OTHER_CONSTANT = 100\n")
            subprocess.run(["git", "init", "-q", folder], check=True)
            subprocess.run(["git", "-C", folder, "add", "--", "count.py", "caller.py", "test_count.py",
                            "unrelated.py"], check=True)
            diff = "--- a/count.py\n+++ b/count.py\n@@ -1,2 +1,2 @@\n def get_count():\n-    return 0\n+    return 1\n"
            chat = Mock()
            chat.complete_json.side_effect = [
                {"findings": [dict(DRAFT, anchor="A2")]}, {"findings": []},
            ]
            findings, trace = review_contracts(diff, chat, None, repository_root=root)
            self.assertEqual(findings, [])
            self.assertTrue(trace["context"])
            for call in chat.complete_json.call_args_list:
                self.assertIn("value = get_count() + 1", call.args[2])
                self.assertIn("assert get_count() == 1", call.args[2])
                self.assertNotIn("OTHER_CONSTANT", call.args[2])

    def test_large_checkout_connects_removed_contracts_and_scopes_added_lines(self):
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            api = ["def current_value():", "    return 1"] + ["# detail"] * 249
            caller = ["from api import current_value", "print(current_value())"]
            (root / "api.py").write_text("\n".join(api))
            (root / "ui.py").write_text("\n".join(caller))
            (root / "worker.py").write_text("save(previous_value())")
            subprocess.run(["git", "init", "-q", folder], check=True)
            subprocess.run(["git", "-C", folder, "add", "--", "."], check=True)
            diff = "--- a/api.py\n+++ b/api.py\n@@ -1 +1,251 @@\n-def previous_value():\n"
            diff += "".join("+" + line + "\n" for line in api)
            diff += "--- /dev/null\n+++ b/ui.py\n@@ -0,0 +1,2 @@\n+from api import current_value\n+print(current_value())\n"
            chat = Mock()
            chat.complete_json.side_effect = [
                {"findings": [DRAFT]}, {"findings": [dict(DRAFT, anchor="A2")]},
                {"decisions": [dict(YES, quote="    return 1")]},
            ]
            _, trace = review_contracts(diff, chat, None, repository_root=root)
            first, second, replay = [call.args[2] for call in chat.complete_json.call_args_list]
            self.assertIn("save(previous_value())", first)
            self.assertIn("print(current_value())", first)
            self.assertNotIn("A253 +", first)
            self.assertIn("A253 +print(current_value())", second)
            self.assertIn("A1 +def current_value()", json.loads(replay)["diff"])
            self.assertEqual([d["path"] for d in trace["drafts"]], ["api.py"])
            self.assertEqual(len(trace["invalid"]), 1)

    def test_wrong_head_is_never_used_as_review_evidence(self):
        with self.assertRaisesRegex(ValueError, "head"):
            review_contracts(PATCH, Mock(), None, repository_root=".", head_sha="e" * 40)

    def test_checkout_arm_requires_real_checkout_and_forwards_both_revisions(self):
        from scripts.compare_flash_recall import review
        case = dict(id="public_17-aa", repository="org/sample", pull_request=17, diff=PATCH,
                    expected_findings=[], source={"label_indices": [], "base_sha": "a" * 40, "head_sha": "b" * 40})
        with self.assertRaisesRegex(ValueError, "checkout"):
            review(case, Mock(), "repository")
        with patch("scripts.compare_flash_recall.review_contracts", side_effect=OSError("stale")) as run:
            with self.assertRaisesRegex(OSError, "stale"):
                review(case, Mock(), "repository", checkout="sample")
        self.assertEqual(run.call_args.kwargs["repository_root"], "sample")
        self.assertEqual(run.call_args.kwargs["base_sha"], "a" * 40)
        self.assertEqual(run.call_args.kwargs["head_sha"], "b" * 40)

    def test_regression_funnel_separates_location_from_semantic_recall(self):
        from scripts.compare_flash_recall import regression_coverage

        case = {"expected_findings": [{"path": "service", "start_line": 3, "end_line": 6},
                                      {"path": "caller", "start_line": 1, "end_line": 1}],
                "source": {"label_indices": [2, 8]}}
        row = {"trace": {"drafts": [{"path": "service", "line": 5}, {"path": "caller", "line": 4}],
                         "decisions": [{"index": 0, "verdict": "unproven"},
                                       {"index": 1, "verdict": "supported"}]},
               "positions": []}
        self.assertEqual(regression_coverage(case, row, {8}), [
            {"reference": 2, "in_file": [0], "in_range": [0], "supported": [], "published_position": False}
        ])

    def test_replay_matches_all_historical_misses_and_excludes_fresh_prs(self):
        from scripts.compare_flash_recall import HISTORICAL, MANIFESTS

        expected = set()
        for case in json.loads(HISTORICAL.read_bytes())["cases"]:
            known = {vote["semantic_reference"] for vote in case["comments"] if vote["audit"] == "reference"}
            expected.update((case["id"], ref) for ref in case["references"] if ref not in known)
        rows = json.loads(HISTORICAL.with_name("repository-regression.json").read_bytes())["previously_missed"]
        self.assertEqual(len(rows), 89)
        self.assertEqual({(row["id"], row["reference"]) for row in rows}, expected)
        fresh = set(json.loads(MANIFESTS["repository"].read_bytes())["samples"])
        for name, path in MANIFESTS.items():
            if name != "repository":
                self.assertTrue(fresh.isdisjoint(json.loads(path.read_bytes())["samples"]))
        pairs = json.loads(HISTORICAL.with_name("repository-holdout.json").read_bytes())["cases"]
        self.assertEqual({p["id"] for p in pairs}, fresh)
        self.assertEqual(sum(len(p["references"]) for p in pairs), 50)

    def test_countercheck_manifest_is_fresh_and_all_paired_counts_are_reconstructible(self):
        import collections
        from scripts.compare_flash_recall import HISTORICAL, MANIFESTS

        cases = json.loads(HISTORICAL.with_name("proof-pairs.json").read_bytes())
        fresh = set(json.loads(MANIFESTS["proof"].read_bytes())["samples"])
        self.assertEqual(fresh, {item["id"] for item in cases["per_case"]})
        for name, location in MANIFESTS.items():
            if name != "proof":
                self.assertTrue(fresh.isdisjoint(json.loads(location.read_bytes())["samples"]))
        complete = [item for item in cases["per_case"] if item["ocr3"]["status"] == "complete"]
        for arm, metrics in cases["paired"].items():
            self.assertEqual(metrics["prs"], len(complete))
            self.assertEqual(metrics["references"], sum(len(c["references"]) for c in complete))
            counts = collections.Counter()
            for case in complete:
                labels = set()
                for record in case[arm]["comments"]:
                    counts[record["judgment"]] += 1
                    if record["judgment"] == "hit":
                        self.assertIn(record["reference"], case["references"])
                        self.assertNotIn(record["reference"], labels)
                        labels.add(record["reference"])
            self.assertEqual(metrics["counts"], dict(counts))

    def test_indexed_references_skip_oversized_files_and_keep_tests(self):
        import subprocess
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "service.py").write_text("use()\n")
            (root / "oversized.py").write_text("counting()\n" * 30001)
            (root / "test_service.py").write_text("assert counting() == 5\n")
            subprocess.run(["git", "init", "-q", directory], check=True)
            subprocess.run(["git", "-C", directory, "add", "service.py", "oversized.py",
                            "test_service.py"], check=True)
            chat = Mock()
            chat.complete_json.return_value = {"findings": []}
            diff = "--- a/service.py\n+++ b/service.py\n@@ -1 +1 @@\n-use()\n+counting()\n"
            _, trace = review_contracts(diff, chat, None, repository_root=root)
            self.assertEqual([item["path"] for item in trace["context"]], ["test_service.py"])

    def test_one_reviewer_loop_cannot_consume_the_other_reviewers_budget(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [DRAFT] * 6},
            {"findings": [DRAFT, dict(DRAFT, anchor="A3", title="Wrong caller")]},
            {"decisions": [YES, dict(YES, index=1, quote="use()")]},
        ]
        results, trace = review_contracts(PATCH, chat, None)
        self.assertEqual({f.path for f in results}, {"service", "caller"})
        self.assertEqual(trace["duplicates"], 6)
        self.assertIn("Wrong count", chat.complete_json.call_args_list[1].args[2])
        self.assertEqual(len(trace["drafts"]), 2)

    def test_commit_301_requires_replay_of_the_lost_file_and_a_real_source_witness(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import subprocess

        source = """async function getFilesForCommit(sha, octokit) {
  const {data: commit} = await octokit.rest.repos.getCommit({ref: sha});
  return commit.files.map(f => f.filename);
}
async function selectFiles(prFiles, octokit) {
  const names = new Set(await getFilesForCommit("example", octokit));
  return prFiles.filter(f => names.has(f));
}
"""
        diff = "--- a/filter.js\n+++ b/filter.js\n@@ -0,0 +1,8 @@\n" + "".join(
            "+" + line for line in source.splitlines(keepends=True)
        )
        issue = dict(anchor="A7", title="Incomplete commit file list", severity="high", confidence=0.92,
                     trigger="Mixed PR. The ordinary commit changes 301 files. package.json is last.",
                     effect="Filtering on the first page drops package.json, skipping the version check.",
                     test="Assert package.json is retained", fix="Follow all pages or keep the entire PR diff")
        unsure = dict(index=0, verdict="unproven", reason="API returns up to 300 files but this is hypothetical",
                      quote="return prFiles.filter(f => names.has(f));")
        confirmed = dict(unsure, verdict="supported", reason="Entry 301 is absent from names and fails has().",
                         witness="return commit.files.map(f => f.filename);")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "filter.js").write_text(source)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "add", "filter.js"], check=True)
            subprocess.run(["git", "-C", tmp, "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                            "commit", "-qm", "Fixture"], check=True)
            for vote, count in [(confirmed, 1), (dict(confirmed, witness="madeUp()"), 0), (unsure, 0)]:
                with self.subTest(vote=vote):
                    chat = Mock()
                    chat.complete_json.side_effect = [
                        {"findings": [issue] * 6}, {"findings": []},
                        {"decisions": [unsure]}, {"decisions": [vote]},
                    ]
                    found, trace = review_contracts(diff, chat, None, repository_root=root)
                    self.assertEqual(len(found), count)
                    self.assertIn("301", chat.complete_json.call_args.args[1])
                    self.assertIn("301", chat.complete_json.call_args_list[0].args[1])
                    self.assertIn("301", chat.complete_json.call_args_list[2].args[1])
                    self.assertEqual(len(trace["manual_review"]), 1 - count)
                    self.assertEqual(trace["duplicates"], 5)
                    if found:
                        self.assertEqual(found[0].line, 7)
                        self.assertEqual(found[0].evidence_refs[0]["tool"], "git_context")

    def test_missing_proof_can_be_replayed_but_only_a_verified_second_line_supports_publishing(self):
        for witness, expected in (("call()", 0), ("return count", 0), ("use()", 0),
                                  ("++ count", 1), ("not in diff", 0)):
            with self.subTest(witness=witness):
                chat = Mock()
                chat.complete_json.side_effect = [
                    {"findings": [DRAFT]}, {"findings": []},
                    {"decisions": [dict(YES, verdict="unproven", reason="Unclear what increments the counter")]},
                    {"decisions": [dict(YES, witness=witness)]},
                ]
                findings, trace = review_contracts(PATCH, chat, None)
                self.assertEqual(len(findings), expected)
                if expected:
                    self.assertEqual(trace["decisions"][0]["prior"]["verdict"], "unproven")
                else:
                    self.assertEqual(len(trace["manual_review"]), 1)

    def test_disproved_drafts_are_not_voted_back_in(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [DRAFT]}, {"findings": []},
            {"decisions": [dict(YES, verdict="contradicted", reason="The guard handles this input")]},
        ]
        self.assertEqual(review_contracts(PATCH, chat, None)[0], [])
        self.assertEqual(chat.complete_json.call_count, 3)

    def test_negative_vote_without_source_line_cannot_be_converted_to_an_acceptance(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [DRAFT]}, {"findings": []},
            {"decisions": [dict(YES, verdict="contradicted", quote="different line")]},
        ]
        findings, trace = review_contracts(PATCH, chat, None)
        self.assertEqual(findings, [])
        self.assertEqual(chat.complete_json.call_count, 3)
        self.assertEqual(len(trace["manual_review"]), 1)

    def test_first_page_loss_is_confirmed_without_trusting_a_models_veto(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from evoagent.review.commit_files import incomplete_file_sets
        from evoagent.diff_parser import parse_unified_diff

        body = """async function listNames(sha, octokit) {
  const {data: entry} = await octokit.rest.repos.getCommit({ ref: sha });
  return entry.files.map(x => x.filename);
}
async function keep(diffPaths, selected, client) {
  const changed = new Set();
  const outputs = await Promise.all(selected.map(x => listNames(x.sha, client)));
  for (const group of outputs) {
    for (const path of group) {
      changed.add(path);
    }
  }
  const kept = diffPaths.filter(path => changed.has(path));
  return kept;
}
"""
        def patch_for(src):
            return "--- a/files.js\n+++ b/files.js\n@@ -0,0 +1,%d @@\n" % len(src.splitlines()) + "".join(
                "+" + line for line in src.splitlines(keepends=True)
            )

        with TemporaryDirectory() as folder:
            def check(source):
                (Path(folder) / "files.js").write_text(source)
                return incomplete_file_sets(folder, parse_unified_diff(patch_for(source)))

            findings = check(body)
            self.assertEqual(len(findings), 1)
            self.assertIn("301", findings[0].test)
            self.assertEqual(findings[0].line, 13)
            for guarded in (
                body.replace("return entry.files.map", "if (entry.files.length >= 300) throw new Error(); return entry.files.map"),
                body.replace("octokit.rest.repos.getCommit", "octokit.paginate"),
                body.replace("changed.add(path)", "other.add(path)"),
                body.replace("listNames(x.sha", "listAllNames(x.sha"),
                body.replace("return kept;", "return diffPaths;"),
                body.replace("ref: sha", "ref: sha, page: 2"),
                body.replace("const kept =", "// const kept =").replace("return kept;", "return [];"),
            ):
                with self.subTest(variant=guarded[:128]):
                    self.assertEqual(check(guarded), [])

            self.assertEqual(len(check(body)), 1)
            import subprocess
            subprocess.run(["git", "init", "-q", folder], check=True)
            chat = Mock()
            chat.complete_json.return_value = {"findings": []}
            findings, trace = review_contracts(patch_for(body), chat, None, repository_root=folder)
            self.assertEqual(len(findings), 1)
            self.assertEqual(trace["verified_limits"][0]["line"], findings[0].line)
            # A model rejecting the proposal cannot erase an independently verified chain.
            proposal = dict(DRAFT, anchor="A13", title="A file on the second page falls out")
            chat.complete_json.side_effect = [
                {"findings": [proposal] * 6}, {"findings": []},
                {"decisions": [dict(YES, verdict="contradicted",
                                     quote=body.splitlines()[12].strip(), reason="The PR list is complete")]},
            ]
            published, audit = review_contracts(patch_for(body), chat, None, repository_root=folder)
            self.assertEqual(audit["duplicates"], 5)
            self.assertEqual([(x.source, x.line) for x in published], [("contract-check", 13)])
