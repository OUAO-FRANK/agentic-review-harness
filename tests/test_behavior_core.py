"""Ordinary regressions at the boundary between reading, challenge and publication."""
import json
import unittest
from unittest.mock import Mock, patch

from evoagent.review.behavior import split_evidence
from evoagent.review.flow import build_flow
from evoagent.review.recall import review_contracts


def add(path, *lines):
    return f"--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + l + "\n" for l in lines)


PRICE = add("cart.py", "balance = 0", "return balance + 1")
REPLACED = "--- a/cart.py\n+++ b/cart.py\n@@ -10 +10 @@\n-return 0\n+return 1\n"
CLAIM = dict(anchor="A2", trigger="zero balance", title="Wrong price", effect="one instead of zero",
             test="Check the displayed total is zero", fix="return balance", confidence=.9)
VOTE = dict(index=0, verdict="supported", introduced=True, reachable=True, violated=True,
            reason="No offset in the input", outcome="returns 1 not 0", source="A1", quote="balance = 0")


def inspect(diff, claims, votes, sources=None, context=None):
    client = Mock()
    client.complete_json.side_effect = [{"findings": claims}, {"decisions": votes}]
    with patch("evoagent.review.behavior.snapshot", return_value=build_flow(sources or {})), \
            patch("evoagent.review.recall.review_context", return_value=context or []):
        result, trace = review_contracts(diff, client, None, behavioral=True,
                                         repository_root="." if context else None)
    return result, trace, [c.args[2] for c in client.complete_json.call_args_list]


class BehaviorCoreTests(unittest.TestCase):
    def test_line_replacement_has_before_evidence_only_for_its_own_anchor(self):
        finding, trace, calls = inspect(REPLACED, [dict(CLAIM, anchor="A1")],
                                        [dict(VOTE, source="D1", quote="return 0")])
        self.assertEqual(len(finding), 1)
        self.assertEqual(json.loads(calls[1])["sources"]["D1"], ["cart.py", 10, "return 0"])
        self.assertEqual(trace["decisions"][0]["challenge"]["side"], "base")
        self.assertNotIn("witness", trace["decisions"][0])
        diff = REPLACED + add("sales.py", "total = 1")
        finding, _, _ = inspect(diff, [CLAIM], [dict(VOTE, source="D1", quote="return 0")])
        self.assertFalse(finding)

    def test_invalid_or_self_refuted_replies_never_decide(self):
        for change in (dict(violated="true", verdict="contradicted"),
                       dict(quote=None, verdict="contradicted", violated=False),
                       dict(violated=False, verdict="contradicted", reachable=1),
                       dict(reason="The claim is false. The code works as intended."),
                       dict(outcome="Actual 1, expected 1"),
                       dict(actual="ok", expected="ok")):
            with self.subTest(change=change):
                findings, trace, _ = inspect(PRICE, [CLAIM], [dict(VOTE, **change)])
                self.assertEqual(findings, [])
                self.assertEqual(len(trace["manual_review"]), 1)

    def test_unrelated_file_cannot_decide_another_claim(self):
        mix = PRICE + add("music.py", "print('music')")
        for verdict in ("supported", "contradicted"):
            vote = dict(VOTE, verdict=verdict, source="A3", quote="print('music')", violated=verdict=="supported")
            found, trace, _ = inspect(mix, [CLAIM, dict(CLAIM, anchor="A3")], [vote])
            self.assertFalse(found)
            self.assertEqual(len(trace["manual_review"]), 2)

    def test_old_caller_reaches_initial_review_even_after_rename(self):
        rename = REPLACED.replace("return 0", "def calcTotals():").replace("return 1", "def tally():")
        caller = dict(path="ui.py", line=3, reason="symbol-use", text="from service import calcTotals\ncalcTotals()")
        _, _, calls = inspect(rename, [], [], context=[caller])
        self.assertIn("ui.py:3", calls[0])

    def test_unindexed_file_remains_eligible_for_patch_context(self):
        diff = "--- a/page.html\n+++ b/page.html\n@@ -4,2 +4,2 @@\n <div v-if='qty'>\n-{{ qty }}\n+{{ qty+1 }}\n"
        diff += add("math.py", "delta = 1")
        _, _, calls = inspect(diff, [dict(CLAIM, anchor="A1")], [], {"math.py": "delta = 1"})
        self.assertIn(["page.html", 4, "<div v-if='qty'>"], json.loads(calls[1])["sources"].values())

    def test_only_exact_direct_split_operands_are_recomputed(self):
        self.assertIsNone(split_evidence("return value.strip().split(':')", " x:y "))
        self.assertIsNone(split_evidence("return 'hello'.split(':')", " x:y "))
        self.assertEqual(split_evidence("return value.split(':')", " x:y "), [" x", "y "])
        diff = add("x.py", "parts = value.split(':')")
        _, _, calls = inspect(diff, [dict(CLAIM, anchor="A1", trigger="value is " + chr(96)+"a:b"+chr(96))], [])
        data = json.loads(calls[1])
        self.assertTrue(data["proposals"][0]["observations"])
        for obs in data["proposals"][0]["observations"]:
            self.assertTrue(obs.get("source") in data["sources"] or obs.get("operand") == "anchor")

    def test_no_anchor_or_partial_content_is_not_silently_counted_as_coverage(self):
        removal = "--- a/lib.py\n+++ b/lib.py\n@@ -1 +0,0 @@\n-return 1\n"
        _, trace, calls = inspect(removal, [], [])
        self.assertEqual(calls, [])
        self.assertEqual(trace.get("coverage", {}).get("removed_only"), 1)
        _, trace, calls = inspect(removal + add("b.py", "n = " + "7"*1000), [], [])
        self.assertEqual(trace["coverage"]["removed_only"], 1)
        self.assertEqual(trace["reviewed_paths"], ["b.py"])
        self.assertTrue("7"*1000 in calls[0] or trace["coverage"]["truncated"] == 1)

    def test_rewording_trigger_and_result_preserves_published_identity(self):
        first, _, _ = inspect(PRICE, [CLAIM], [VOTE])
        other, _, _ = inspect(PRICE, [dict(CLAIM, trigger="balance is zero", effect="charged one")], [VOTE])
        self.assertEqual(first[0].rule_id, other[0].rule_id)

    def test_separate_functions_with_same_reproduction_are_not_collapsed(self):
        diff = add("billing.py", "def wholesale():", "    return price + 1", "def retail():", "    return price + 1")
        _, t, _ = inspect(diff, [CLAIM, dict(CLAIM, anchor="A4")], [])
        self.assertEqual(len(t["drafts"]), 2)

    def test_separate_branches_in_one_function_retain_each_failure_location(self):
        diff = add("billing.py", "def charge(price, delivery):", "    if delivery:",
                   "        return price + 1", "    return price + 1")
        _, trace, _ = inspect(diff, [dict(CLAIM, anchor="A3"), dict(CLAIM, anchor="A4")], [])
        self.assertEqual([c["line"] for c in trace["drafts"]], [3, 4])

    def test_synthesized_counterexample_cannot_displace_its_real_source(self):
        claim = dict(CLAIM, anchor="A1")
        findings, trace, _ = inspect(add("x.py", "return 1"), [claim], [dict(VOTE, source="D1", quote="return 0")])
        self.assertFalse(findings)
        self.assertEqual(len(trace["manual_review"]), 1)

    def test_concrete_loop_candidate_is_challenged_on_empty_first_pass(self):
        lines = ["let result = days.map { day in", "    return DateFormatter().string(from: day.date)", "}"]
        diff = add("report.swift", *lines)
        source = {"report.swift": "\n".join(lines)}
        found, trace, calls = inspect(diff, [], [], source)
        self.assertEqual(len(calls), 2)
        self.assertEqual(found, [])
        self.assertEqual(len(trace["manual_review"]), 1)
        self.assertEqual(trace["drafts"][0]["origin"], "allocation")
        vote = dict(VOTE, quote=lines[0], actual="two constructions", expected="one reusable formatter")
        vote.pop("outcome")
        found, trace, _ = inspect(diff, [], [vote], source)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].line, 2)
        lines[1] = "    return cached.string(from: day.date)"
        _, trace, calls = inspect(add("report.swift", *lines), [], [], {"report.swift": "\n".join(lines)})
        self.assertEqual(len(calls), 1)
        self.assertFalse(trace["drafts"])

    def test_missing_independent_quote_does_not_suppress_even_with_a_valid_id(self):
        vote = dict(VOTE, violated=False, verdict="contradicted")
        del vote["quote"]
        _, trace, _ = inspect(PRICE, [CLAIM], [vote])
        self.assertEqual(len(trace["manual_review"]), 1)

    def test_explicit_actual_and_expected_are_supported_without_legacy_outcome(self):
        vote = dict(VOTE, actual="1", expected="0")
        del vote["outcome"]
        found, t, _ = inspect(PRICE, [CLAIM], [vote])
        self.assertEqual(len(found), 1)
        self.assertIn("Observed 1", t["decisions"][0]["outcome"])

    def test_changed_definitions_and_unchanged_users_are_visible_on_the_right_unit(self):
        first = add("model.py", "def compute_rate():", "    return 5")
        tail = add("view.py", *["spacing = 42"]*180, "amount = compute_rate()")
        sources = {"model.py": "def compute_rate():\n    return 5",
                   "view.py": "from model import compute_rate\n" + "spacing = 42\n"*179 + "amount = compute_rate()"}
        chat = Mock()
        chat.complete_json.return_value = {"findings":[]}
        with patch("evoagent.review.behavior.snapshot", return_value=build_flow(sources)):
            review_contracts(first+tail, chat, None, behavioral=True)
        last = chat.complete_json.call_args.args[2]
        self.assertIn("model.py:1", last)

    def test_deletion_context_in_mixed_patch_is_not_lost_or_reported_as_unseen(self):
        diff = ("--- a/cart.py\n+++ b/cart.py\n@@ -1 +0,0 @@\n-return old_total()\n"
                "@@ -30,2 +29,2 @@\n-old = 1\n keep = True\n+return balance\n")
        _, trace, calls = inspect(diff, [], [])
        self.assertIn("-return old_total()", calls[0])
        self.assertEqual(trace["coverage"]["removed_only"], 0)

    def test_oversized_statement_is_explicitly_incomplete(self):
        _, trace, _ = inspect(add("cart.py", "t = " + "7" * 12000), [], [])
        self.assertEqual(trace["coverage"]["truncated"], 1)
