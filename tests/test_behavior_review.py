import json
import unittest
from unittest.mock import Mock

from evoagent.review.recall import review_contracts


def patch(path, *lines):
    return f"--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(
        f"+{line}\n" for line in lines
    )


def draft(anchor="A2", **overrides):
    return dict(dict(anchor=anchor, title="Incorrect total", trigger="A zero balance", effect="Returns 1",
                     fix="Use the balance", test="Expect 0", confidence=0.9), **overrides)


DIFF = patch("main.py", "balance = 0", "return balance + 1")


class BehaviorReviewTests(unittest.TestCase):
    def test_tiny_change_has_one_discovery_pass_and_no_unnecessary_votes(self):
        client = Mock()
        client.complete_json.return_value = {"findings": []}
        results, trace = review_contracts(DIFF, client, None, behavioral=True)
        self.assertEqual(results, [])
        self.assertEqual(client.complete_json.call_count, 1)
        self.assertEqual(trace["coverage"]["assigned"], 2)
        self.assertEqual(trace["gates"]["accepted"], 0)

    def test_large_file_and_small_tail_have_bounded_disjoint_discovery(self):
        diff = patch("big.py", *(f"data_{i} = load({i})" for i in range(800)))
        diff += patch("caller.py", "return compute()")
        chat = Mock()
        chat.complete_json.return_value = {"findings": []}
        _, trace = review_contracts(diff, chat, None, behavioral=True)
        self.assertEqual(trace["coverage"]["assigned"], 801)
        self.assertGreater(len(trace["units"]), 1)
        self.assertEqual(sum(u["anchors"] for u in trace["units"]), 801)
        self.assertLess(max(len(c.args[2]) for c in chat.complete_json.call_args_list), 22000)
        self.assertEqual(sum("A801 +return compute()" in c.args[2] for c in chat.complete_json.call_args_list), 1)

    def test_root_dedup_retains_two_distinct_failures_on_one_statement(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft(), draft(title="Off by one"), draft(title="Overflow", trigger="At max",
                                                                     effect="Overflows")]},
            {"decisions": [dict(index=i, source="A1", verdict="supported", quote="balance = 0",
                                introduced=True, reachable=True, violated=True, reason="No check on addition",
                                outcome="The changed result is observable") for i in (0, 1)]}]
        found, trace = review_contracts(DIFF, chat, None, behavioral=True)
        self.assertEqual(len(found), 2)
        self.assertEqual(trace["duplicates"], 1)
        self.assertEqual(len(json.loads(chat.complete_json.call_args.args[2])["proposals"]), 2)

    def test_missing_mismatched_or_conflicting_counterevidence_cannot_veto(self):
        for source, verdict in [("A2", "unproven"), ("S444", "unproven"), ("A1", "contradicted")]:
            chat = Mock()
            chat.complete_json.side_effect = [
                {"findings": [draft()]},
                {"decisions": [dict(index=0, verdict="contradicted", source=source, reason="Earlier check", quote="balance = 0",
                                    introduced=True, reachable=False, violated=False,
                                    outcome="The branch skips the addition")]}]
            found, trace = review_contracts(DIFF, chat, None, behavioral=True)
            self.assertFalse(found)
            self.assertEqual(trace["decisions"][0]["verdict"], verdict)
            self.assertEqual(len(trace["manual_review"]), int(verdict == "unproven"))

    def test_literal_split_is_recomputed_without_evaluating_any_code(self):
        from evoagent.review.behavior import split_evidence
        actual = r"C:\data:/out:ro"
        self.assertEqual(split_evidence("parts = value.rsplit(':', 2)", actual),
                         [r"C:\data", "/out", "ro"])
        for code in ["parts = foo.rsplit(sep(), 2)", "value.split(':', size)", "call()", "# value.split(':')"]:
            self.assertIsNone(split_evidence(code, actual))
        diff = patch("paths.py", "def split_path(value):", "    return value.rsplit(':', 2)")
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft(trigger=f"Windows path `{actual}`")]},
            {"decisions": [dict(index=0, source="A1", verdict="unproven", reason="Incorrect computation")]}]
        review_contracts(diff, chat, None, behavioral=True)
        data = json.loads(chat.complete_json.call_args.args[2])
        self.assertEqual(data["proposals"][0]["observations"][0]["result"], [r"C:\data", "/out", "ro"])

    def test_behavior_probes_have_negative_controls(self):
        from evoagent.review.behavior import focus
        examples = [
            ("await input.CopyToAsync(cache);", "overlap", "await Fetch();"),
            ("Store[.items] = [old]", "overwrite", "Store[.items].append(old)"),
            ('label(enabled ? "yes" : "yes")', "identical", 'label(enabled ? "yes" : "no")'),
            ("if let item = list.first {", "empty", "if let item = list.lastIndex {"),
            ("let f = DateFormatter()", "allocation", "let f = sharedFormatter"),
        ]
        for text, marker, control in examples:
            self.assertIn(marker, focus(text))
            self.assertNotIn(marker, focus(control))


    def test_unchanged_guard_is_real_counterevidence_in_patch_only_mode(self):
        diff = "--- a/p.py\n+++ b/p.py\n@@ -4,3 +4,3 @@\n if not items:\n     return 0\n-return 2\n+return items[0]\n"
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft("A1")]},
            {"decisions": [dict(index=0, source="S1", verdict="contradicted", reason="Early return",
                                quote="if not items:", introduced=True, reachable=False, violated=False,
                                outcome="No indexing of empty items")]}]
        _, trace = review_contracts(diff, chat, None, behavioral=True)
        data = json.loads(chat.complete_json.call_args.args[2])
        self.assertIn(["p.py", 4, "if not items:"], data["sources"].values())
        self.assertEqual(trace["decisions"][0]["verdict"], "contradicted")

    def test_changed_producer_and_consumer_same_effect_reach_review_once(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft("A1"), draft("A2", title="Different wording")]},
            {"decisions": []}]
        _, trace = review_contracts(DIFF, chat, None, behavioral=True)
        self.assertEqual(len(trace["drafts"]), 1)
        self.assertEqual(trace["duplicates"], 1)

    def test_generated_files_are_outside_the_review_and_reported(self):
        chat = Mock()
        chat.complete_json.return_value = {"findings": []}
        _, trace = review_contracts(patch("dist/chunk.js", "generated()") + DIFF, chat, None, behavioral=True)
        self.assertNotIn("generated()", chat.complete_json.call_args.args[2])
        self.assertEqual(trace["coverage"]["excluded"], 1)

    def test_structured_votes_under_a_single_alias_keep_their_original_semantics(self):
        vote = dict(index=0, source="A1", verdict="supported", quote="balance = 0",
                                introduced=True, reachable=True, violated=True, reason="Input is zero", outcome="One returned")
        for key in ("proposals", "findings"):
            chat = Mock()
            chat.complete_json.side_effect = [{"findings": [draft()]}, {key: [vote]}]
            found, trace = review_contracts(DIFF, chat, None, behavioral=True)
            self.assertEqual(len(found), 1)
            self.assertEqual(trace["decisions"][0]["verdict"], "supported")
        for invalid in ({"findings": [draft()]}, {"findings": []},
                        {"findings": [vote], "proposals": [vote]}):
            chat = Mock()
            chat.complete_json.side_effect = [{"findings": [draft()]}, invalid]
            with self.assertRaises(ValueError):
                review_contracts(DIFF, chat, None, behavioral=True)

    def test_only_alternative_source_ids_are_presented_to_the_checker(self):
        chat = Mock()

        def inspect(role, system, user, ledger, max_tokens):
            if role == "behavior-reviewer":
                return {"findings": [draft()]}
            payload = json.loads(user)
            self.assertNotIn("anchor", payload["proposals"][0])
            self.assertNotIn("A2", payload["sources"])
            self.assertNotIn("return balance + 1", [line[-1] for line in payload["sources"].values()])
            return {"decisions": [dict(index=0, source="A1", verdict="supported", quote="balance = 0",
                                introduced=True, reachable=True, violated=True, reason="The zero is used",
                                        outcome="One instead of zero")]}

        chat.complete_json.side_effect = inspect
        self.assertEqual(1, len(review_contracts(DIFF, chat, None, behavioral=True)[0]))

    def test_missing_source_preserves_reason_but_not_unverified_verdict(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft()]},
            {"decisions": [dict(index=0, source="A2", verdict="contradicted", reason="Same line again",
                                outcome="No error")]}]
        results, trace = review_contracts(DIFF, chat, None, behavioral=True)
        self.assertFalse(results)
        self.assertEqual(trace["decisions"][0]["verdict"], "unproven")
        self.assertEqual(trace["decisions"][0]["review_reason"], "Same line again")

    def test_consumer_lookup_brings_distant_cleanup_into_the_recheck(self):
        from evoagent.review.behavior import _sources
        from evoagent.review.flow import build_flow
        from evoagent.models import ChangedLine
        lines = ["await writer.WriteAsync(cacheStream);"] + [""] * 80 + ["await cacheStream.DisposeAsync();"]
        flow = build_flow({"page.cs": "\n".join(lines)})
        anchors = {"A1": ChangedLine("page.cs", 1, lines[0])}
        claim = dict(path="page.cs", line=1, evidence=lines[0], title="Use during cleanup", anchor="A1")
        sources = _sources([claim], anchors, flow, [])
        self.assertIn(("page.cs", 82, lines[-1]), sources.values())

    def test_second_source_id_must_not_override_a_mismatched_quote(self):
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft()]},
            {"decisions": [dict(index=0, source="A1", quote="balance = 99", verdict="supported",
                                introduced=True, reachable=True, violated=True,
                                reason="Number loaded", outcome="Bad result")]}]
        self.assertFalse(review_contracts(DIFF, chat, None, behavioral=True)[0])

    def test_approval_requires_an_explicit_failure_and_exact_second_statement(self):
        valid = dict(index=0, source="A1", quote="balance = 0", verdict="supported",
                     reason="Adding one even for zero", outcome="Actual 1 expected 0",
                     introduced=True, reachable=True, violated=True)
        for override in ({"introduced": False}, {"violated": False}, {"reachable": "yes"},
                         {"quote": None}, {"quote": ""}):
            chat = Mock()
            chat.complete_json.side_effect = [{"findings": [draft()]}, {"decisions": [dict(valid, **override)]}]
            results, trace = review_contracts(DIFF, chat, None, behavioral=True)
            self.assertEqual(results, [], override)
            self.assertEqual(trace["decisions"][0]["verdict"], "unproven")

    def test_combined_outcome_needs_strict_flags_and_independent_quote(self):
        valid = dict(index=0, source="A1", quote="balance = 0", verdict="supported",
                     reason="Zero is added to one without any guard. Returns 1 instead of 0.",
                     introduced=True, reachable=True, violated=True)
        for key in ("decisions", "findings"):
            for override in ({}, {"source": "A2"}, {"quote": "balance = 99"}, {"reason": ""},
                             {"introduced": False}, {"reachable": 1}, {"violated": None},
                             {"outcome": "  "}, {"quote": None}):
                with self.subTest(key=key, override=override):
                    chat = Mock()
                    chat.complete_json.side_effect = [{"findings": [draft()]}, {key: [dict(valid, **override)]}]
                    found, trace = review_contracts(DIFF, chat, None, behavioral=True)
                    self.assertEqual(found, [])
                    self.assertEqual(len(trace["manual_review"]), 1)
                    if not override:
                        self.assertEqual(trace["decisions"][0]["verdict"], "unproven")
                        self.assertEqual(trace["decisions"][0]["assessment"], "supported")
                        self.assertNotIn("outcome", trace["decisions"][0])
                        self.assertEqual(trace["decisions"][0]["review_reason"], valid["reason"])

    def test_combined_rejection_requires_evidence_and_consistent_flags(self):
        vote = dict(index=0, source="A1", quote="balance = 0", verdict="contradicted",
                    reason="The input is fixed at zero so the negative path is unreachable.",
                    introduced=True, reachable=False, violated=False)
        for override in ({}, {"reachable": True, "violated": True}, {"quote": ""}, {"violated": "no"}):
            chat = Mock()
            chat.complete_json.side_effect = [{"findings": [draft()]}, {"decisions": [dict(vote, **override)]}]
            found, trace = review_contracts(DIFF, chat, None, behavioral=True)
            self.assertFalse(found)
            self.assertEqual(trace["decisions"][0]["verdict"], "unproven" if override else "contradicted")

    def test_frozen_mixed_reason_alone_cannot_release_a_claim(self):
        vote = dict(index=0, source="A1", quote="balance = 0", verdict="supported", reason="No guard",
                    introduced=True, reachable=True, violated=True)
        chat = Mock()
        chat.complete_json.side_effect = [{"findings": [draft()]}, {"decisions": [vote]}]
        findings, trace = review_contracts(DIFF, chat, None, behavioral=True)
        self.assertFalse(findings)
        self.assertEqual(len(trace["manual_review"]), 1)
        self.assertEqual(trace["decisions"][0]["review_reason"], "No guard")

    def test_changed_behavior_observations_include_inputs_and_distinct_statements(self):
        from evoagent.review.behavior import local_facts
        cases = [
            ("identical", ['Label(flag ? "on" : "on")', '})', '.tint(flag ? .blue : .red)'],
             1, 'Label(flag ? "on" : "off")'),
            ("allocation", ["let rows = visits.map { visit in", "    let stamp = DateFormatter().string(from: visit.day)",
                            "    return stamp", "}"], 2, "    let stamp = shared.string(from: visit.day)"),
            ("overwrite", ["func moveItems() {", "  let old = Store[.items]", "  guard !old.isEmpty else { return }",
                           "  let next = Bucket(items: old)", "  Store[.folders] = [next]", "  Store[.items] = []", "}"],
             5, "  Store[.folders].append(next)"),
        ]
        for kind, lines, line, fixed in cases:
            with self.subTest(kind=kind):
                def facts(source, changed):
                    return local_facts("code.swift", source, changed)
                got, = facts(lines, {line})
                self.assertEqual((got["kind"], got["line"]), (kind, line))
                self.assertTrue(got["fact"] and got["related"])
                self.assertNotIn(line, got["related"])
                self.assertFalse(facts(lines, set()))
                self.assertFalse(facts([*lines[:line-1], fixed, *lines[line:]], {line}))
                self.assertFalse(facts([*lines[:line-1], "// " + lines[line-1], *lines[line:]], {line}))

    def test_guarded_migration_cached_or_outside_loop_and_unrelated_color_do_not_prove_a_defect(self):
        from evoagent.review.behavior import local_facts
        for lines in [
            ["func migrate() {", "guard Store[.target].isEmpty else { return }", "let old = Store[.old]",
             "guard !old.isEmpty else { return }", "let pack = Set(old)", "Store[.target] = [pack]",
             "Store[.old] = []", "}"],
            ["names.map { person in", "    return person.name", "}", "let text = DateFormatter().string(from: now)"],
            ["items.map { item in", "    let label = formatter.string(from: item.date)", "}"],
            ['Icon(enabled ? "same" : "same")', ".color(visible ? .red : .green)"],
            ['/*', 'Icon(enabled ? "same" : "same")', ".color(enabled ? .red : .green)", '*/'],
        ]:
            self.assertEqual(local_facts("p.swift", lines, set(range(1, len(lines)+1))), [], lines)

    def test_same_repro_across_units_is_reviewed_once(self):
        diff = patch("mostly.py", *["x += 1" for _ in range(181)])
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft("A1")]}, {"findings": [draft("A181")]}, {"decisions": []}]
        _, trace = review_contracts(diff, chat, None, behavioral=True)
        self.assertEqual(trace["duplicates"], 1)
        self.assertEqual(len(trace["drafts"]), 1)

    def test_source_observations_feed_both_stages_without_granting_approval(self):
        from unittest.mock import patch as replace
        from evoagent.review.flow import build_flow
        lines = ["let rows = dates.map { day in", "    let date = DateFormatter().string(from: day.value)", "}"]
        flow = build_flow({"app.swift": "\n".join(lines)})
        chat = Mock()
        chat.complete_json.side_effect = [{"findings": [draft()]}, {"decisions": []}]
        with replace("evoagent.review.behavior.snapshot", return_value=flow):
            out, trace = review_contracts(patch("app.swift", *lines), chat, None, behavioral=True)
        self.assertFalse(out)
        self.assertEqual(trace["observations"], [dict(kind="allocation", anchor="A2", related=[1])])
        self.assertIn("A2 allocation evidence", chat.complete_json.call_args_list[0].args[2])
        check = json.loads(chat.complete_json.call_args.args[2])
        self.assertEqual(check["proposals"][0]["path_checks"][0]["related"], [1])
        self.assertIn("twice", check["proposals"][0]["path_checks"][0]["fact"])
        self.assertIn("A1", check["sources"])

    def test_batch_selects_independent_sources_for_each_claim_and_rejects_self_citations(self):
        diff = patch("main.py", "start = 2", "cost = start + 1", "return cost + 1")
        chat = Mock()
        chat.complete_json.side_effect = [
            {"findings": [draft(), draft("A3", trigger="A different input")]},
            {"decisions": [dict(index=0, verdict="supported", source="A2", quote="cost = start + 1",
                                reason="No guard", outcome="Incorrect cost", introduced=True,
                                reachable=True, violated=True)]}]
        findings, trace = review_contracts(diff, chat, None, behavioral=True)
        body = json.loads(chat.complete_json.call_args.args[2])
        for claim in body["proposals"]:
            self.assertIn("A1", claim["check_sources"])
            self.assertTrue(all(body["sources"][key][1] != claim["line"] for key in claim["check_sources"]))
        self.assertFalse(findings)
        self.assertEqual(trace["decisions"][0]["reason"], "Proposal cited itself")

    def test_full_checkout_links_unchanged_typescript_alias_in_draft(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from evoagent.review.behavior import snapshot
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "cart.ts").write_text("export function total() { return 2; }")
            (repo / "page.ts").write_text("import { total as cost } from './cart';\nconst due = cost();")
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "add", "cart.ts", "page.ts"], check=True)
            index = snapshot(tmp, ["cart.ts"], [])
            self.assertIn(("page.ts", 2), list(index.sites("cart.ts", 1)))

    def test_repeated_guard_is_resolved_by_its_verified_coordinate(self):
        from evoagent.diff_parser import parse_unified_diff
        from evoagent.review.recall import _witness_line
        parsed = parse_unified_diff(patch("page.cs", "await Close();", "await Copy();", "await Close();"))
        claim = dict(path="page.cs", line=2, evidence="await Copy();")
        vote = dict(witness="await Close();", challenge=dict(path="page.cs", line=1))
        self.assertEqual(_witness_line(vote, claim, parsed), 1)
        for invalid in (dict(path="other.cs", line=1), dict(path="page.cs", line=2), {}):
            self.assertIsNone(_witness_line(dict(vote, challenge=invalid), claim, parsed))
