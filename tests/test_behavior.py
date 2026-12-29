"""Offline behavior witnesses use two versioned programs, never a live interpreter."""
import unittest

from evoagent.review.behavior import inspect_change, decide, SourceQueries
from evoagent.review.snapshot import Snapshot


BEFORE = "def first(items):\n    if not items: return None\n    return items[0]\n"
AFTER = "def first(items):\n    return items[0]\n"
CALLER = "from .items import first as pick\nresult = pick([])\n"
DIFF = "--- a/app/items.py\n+++ b/app/items.py\n@@ -1,3 +1,2 @@\n def first(items):\n-    if not items: return None\n     return items[0]\n"


def example(caller=CALLER, *, old=BEFORE, new=AFTER, other=None):
    common = {"app/main.py": caller, **(other or {})}
    return Snapshot("git", "a"*40, "b"*40, {**common, "app/items.py": old},
                    {**common, "app/items.py": new}, ())


class BehaviorTests(unittest.TestCase):
    def test_pure_deletion_is_proven_from_an_aliased_real_caller(self):
        result = inspect_change(example(), DIFF)
        self.assertEqual(result["examined"], ["app/items.py"])
        proof, = result["decisions"]
        self.assertEqual(proof["status"], "confirmed")
        witness = proof["witness"]
        self.assertEqual(witness["before"]["value"], None)
        self.assertEqual(witness["after"]["error"], "IndexError")
        self.assertEqual(witness["caller"]["path"], "app/main.py")
        self.assertEqual(witness["change"]["side"], "base")
        self.assertEqual(witness["after"]["sha"], "b"*40)
        self.assertEqual(witness["before"]["sha"], "a"*40)
        self.assertEqual(witness["before"]["branches"][0]["taken"], True)
        self.assertEqual(result["llm_calls"], 0)

    def test_reversed_values_missing_proof_and_unrelated_consumer_are_never_accepted(self):
        proof = inspect_change(example(), DIFF)["decisions"][0]["witness"]
        claim = {"caller": proof["caller"], "before": proof["before"], "after": proof["after"]}
        self.assertEqual(decide(proof, claim)["status"], "confirmed")
        for invalid in [dict(claim, before=claim["after"], after=claim["before"]),
                        dict(claim, caller=proof["change"]),
                        dict(claim, caller=dict(claim["caller"], path="other.py")), {}]:
            self.assertEqual(decide(proof, invalid)["status"], "needs-review")

    def test_blocking_path_is_independent_and_unreachable_calls_do_not_confirm(self):
        caller = "from .items import first as pick\nitems = []\nif items:\n    result = pick(items)\n"
        result = inspect_change(example(caller), DIFF)
        decision, = result["decisions"]
        self.assertEqual(decision["status"], "refuted")
        self.assertEqual(decision["witness"]["blocker"]["line"], 3)
        opposite = inspect_change(example(caller.replace("if items", "if not items")), DIFF)
        self.assertEqual(opposite["decisions"][0]["status"], "confirmed")

    def test_shadowing_and_unknown_effects_do_not_prove_a_failure(self):
        for code in ("from other import first as pick\nresult = pick([])\n",
                     "from .items import first as pick\npick = other\nresult = pick([])\n",
                     "from .items import first as pick\nif enabled:\n    result = pick([])\n",
                     "from .items import first as pick\nresult = pick(get_data())\n",
                     "from .items import first as pick\ntry:\n    result = pick([])\nexcept IndexError:\n    pass\n",
                     "from .items import first as pick\ndef unused():\n    return pick([])\n"):
            result = inspect_change(example(code), DIFF)
            self.assertFalse(any(d["status"] == "confirmed" for d in result["decisions"]), code)
        changed_caller = example()
        changed_caller.base["app/main.py"] = "result = 0\n"
        self.assertFalse(any(d["status"] == "confirmed" for d in
                             inspect_change(changed_caller, DIFF)["decisions"]))

    def test_forwarded_values_and_guard_edges_survive_a_four_file_path(self):
        from evoagent.review.behavior import confirmed_findings

        main = "from .api import process as run\nassert run([[]]) == None\n"
        files = {
            "app/api.py": "from . import service as inner\n\ndef process(batch):\n"
                          "    if not batch: return None\n    selected = batch[0]\n"
                          "    return inner.load(selected)\n",
            "app/service.py": "from .items import first as pick\n\ndef load(value):\n    return pick(value)\n",
        }
        source = example(main, other=files)
        result = inspect_change(source, DIFF)
        proof, = [d["witness"] for d in result["decisions"] if d["status"] == "confirmed"]
        self.assertEqual(proof["args"], [[]])
        self.assertEqual(proof["entry_args"], [[[]]])
        self.assertEqual(proof["caller"]["path"], "app/main.py")
        self.assertEqual([(h["path"], h["line"]) for h in proof["via"]],
                         [("app/api.py", 6), ("app/service.py", 4)])
        self.assertEqual(proof["via"][0]["branches"], [{"line": 4, "taken": False}])
        finding, = confirmed_findings(result, source)
        self.assertEqual([p["path"] for p in finding.call_chain],
                         ["app/main.py", "app/api.py", "app/service.py", "app/items.py"])
        self.assertTrue(any(row["operation"] == "forward" and row["status"] == "found"
                            for row in result["queries"]))
        self.assertFalse(inspect_change(example(main.replace("[[]]", "[]"), other=files), DIFF)["decisions"])
        source.base["app/service.py"] += "# not the same intermediate\n"
        self.assertFalse(inspect_change(source, DIFF)["decisions"])

    def test_alias_and_forwarding_require_unique_unshadowed_effect_free_calls(self):
        main = "import app.service as api\nvalue = api.load([])\n"
        wrapper = "from .items import first\n\ndef load(value):\n    return first(value)\n"
        valid = example(main, other={"app/service.py": wrapper})
        self.assertEqual(inspect_change(valid, DIFF)["decisions"][0]["status"], "confirmed")
        for unsupported in [
            wrapper + "load = other\n",
            wrapper.replace("return first(value)", "return first(other(value))"),
            wrapper.replace("return first(value)", "first = value\n    return first([])"),
            wrapper.replace("load(value)", "load(first)").replace("first(value)", "first([])"),
            wrapper.replace("def load", "@cached\ndef load"),
            wrapper.replace("return first(value)", "try: return first(value)\n    except IndexError: return None"),
            wrapper + "def load(value):\n    return None\n",
            wrapper.replace("return first(value)", "return first(value)\n    yield 123"),
        ]:
            snapshot = example(main, other={"app/service.py": unsupported})
            self.assertFalse(inspect_change(snapshot, DIFF)["decisions"], unsupported)
        blocked = inspect_change(valid, DIFF, limit=3)
        self.assertIn("query-budget", blocked["gaps"])
        self.assertFalse(blocked["decisions"])

    def test_forwarding_tracks_transformed_arguments_but_does_not_invent_an_assertion(self):
        before = "def adjust(amount):\n    return amount + 1\n"
        after = before.replace("+", "-")
        diff = "--- a/app/items.py\n+++ b/app/items.py\n@@ -2 +2 @@\n-    return amount + 1\n+    return amount - 1\n"
        adapter = "from .items import adjust as convert\n\ndef bill(n):\n    return convert(n * 2)\n"
        for expression, expected in [("assert bill(3) == 7", "confirmed"),
                                     ("assert bill(3) == 5", "needs-review"),
                                     ("value = bill(3)", "needs-review")]:
            source = example("from .service import bill\n" + expression + "\n", old=before, new=after,
                             other={"app/service.py": adapter})
            decision, = inspect_change(source, diff)["decisions"]
            self.assertEqual(decision["status"], expected)
            self.assertEqual(decision["witness"]["args"], [6])

    def test_unreachable_generators_and_rebound_names_never_establish_a_caller(self):
        generator = AFTER + "    yield 3\n"
        self.assertFalse(any(d["status"] == "confirmed" for d in
                             inspect_change(example(new=generator), DIFF)["decisions"]))
        source = example("", other={"app/test_main.py": "from .items import first\n"
                                    "def test_pick():\n    assert first([]) == None\n    first = other\n"})
        self.assertFalse(inspect_change(source, DIFF)["decisions"])

    def test_forwarding_is_bounded_and_module_rebinding_invalidates_the_test(self):
        source = example("", other={"app/test_caller.py": (
            "from .items import first\n"
            "def test_first():\n    assert first([]) == None\n"
            "first = replacement\n"
        )})
        self.assertFalse(inspect_change(source, DIFF)["decisions"])
        wrappers = {}
        target, name = "items", "first"
        for i in range(5):
            wrapper = f"proxy_{i}"
            wrappers[f"app/{wrapper}.py"] = (
                f"from .{target} import {name} as invoke\n"
                "def proxy(value):\n    return invoke(value)\n"
            )
            target, name = wrapper, "proxy"
        main = f"from .{target} import proxy\nresult = proxy([])\n"
        limited = inspect_change(example(main, other=wrappers), DIFF)
        self.assertIn("call-chain-limit", limited["gaps"])
        self.assertFalse(limited["decisions"])

    def test_query_cache_budget_ambiguity_and_missing_target_are_distinct(self):
        index = SourceQueries(example().head, limit=2)
        for who in ["one", "two"]:
            response = index.lookup(who, "app/items.py", "first", "callers")
            self.assertEqual(response["status"], "found")
        self.assertTrue(index.log[-1]["cached"])
        self.assertEqual(index.log[-1]["candidate"], "two")
        self.assertIn("expected", index.log[-1])
        self.assertEqual(index.lookup("one", "app/items.py", "other", "definition")["status"], "missing")
        self.assertEqual(index.lookup("one", "app/items.py", "first", "tests")["status"], "exhausted")
        ambiguous = SourceQueries(example(new=BEFORE+AFTER).head)
        self.assertEqual(ambiguous.lookup("one", "app/items.py", "first", "definition")["status"], "ambiguous")
        self.assertIn("query-budget", inspect_change(example(), DIFF, limit=0)["gaps"])

    def test_behavior_changes_need_an_observed_invariant(self):
        before = "def adjust(amount):\n    return amount + 1\n"
        after = before.replace("+", "-")
        diff = "--- a/app/items.py\n+++ b/app/items.py\n@@ -2 +2 @@\n-    return amount + 1\n+    return amount - 1\n"
        caller = "from .items import adjust\nresult = adjust(2)\n"
        change = inspect_change(example(caller, old=before, new=after), diff)
        self.assertFalse(any(d["status"] == "confirmed" for d in change["decisions"]))
        test = "from .items import adjust\ndef test_rate():\n    assert adjust(2) == 3\n"
        snapshot = example("", old=before, new=after, other={"app/test_rate.py": test})
        verified = inspect_change(snapshot, diff)
        self.assertEqual(verified["decisions"][0]["status"], "confirmed")
        self.assertEqual(verified["decisions"][0]["witness"]["caller"]["line"], 3)

    def test_javascript_has_the_same_protocol_and_requires_resolved_import(self):
        before = "export function adjust(amount) { return amount + 1; }\n"
        after = before.replace("+", "-")
        test = ("import assert from 'node:assert/strict';\n"
                "import { adjust as price } from './rates.js';\nassert.equal(price(2), 3);\n")
        diff = "--- a/rates.js\n+++ b/rates.js\n@@ -1 +1 @@\n-" + before + "+" + after
        for source, confirmed in [(test, True), (test.replace("rates", "unused"), False),
                                  (test.replace(", 3);", ", 4);"), False)]:
            snapshot = Snapshot("git", "1"*40, "2"*40, {"rates.js": before, "rates.test.js": source},
                                {"rates.js": after, "rates.test.js": source}, ())
            result = inspect_change(snapshot, diff)
            matches = [d for d in result["decisions"] if d["status"] == "confirmed"]
            self.assertEqual(bool(matches), confirmed)
            self.assertEqual(result["llm_calls"], 0)
            if confirmed:
                self.assertEqual(matches[0]["witness"]["caller"]["line"], 3)
                self.assertEqual(matches[0]["witness"]["after"]["value"], 1)

    def test_only_complete_independent_proofs_become_publishable(self):
        from evoagent.publication import build_review_payload
        from evoagent.review.coverage import describe
        from evoagent.review.policy import Policies
        from evoagent.review.workspace import Workspace
        from evoagent.models import ReviewReport

        policy = Policies.load(None).resolve("team", "org/app")
        workspace = Workspace(policy, example(), policy.classify(DIFF), DIFF, "")
        report = ReviewReport("org/app", 1, "No added lines", "low")
        workspace.annotate(report, {})
        describe(report, DIFF, {})
        finding, = report.findings
        self.assertEqual(finding.source, "behavior")
        self.assertEqual(finding.gate["side"], "base")
        self.assertEqual(report.execution["coverage"]["status"], "complete")
        self.assertEqual(report.execution["coverage"]["reviewed"], 1)
        payload = build_review_payload(report.to_dict(), "b"*40, {("app/items.py", finding.line)})
        self.assertFalse(payload["comments"])
        self.assertIn("IndexError", payload["body"])
        self.assertIn("app/main.py", payload["body"])

    def test_call_chain_location_or_tool_id_alone_does_not_verify_behavior(self):
        from evoagent.review.falsifier import EvidenceFalsifier
        from evoagent.diff_parser import parse_unified_diff
        from evoagent.models import Finding, Severity

        line = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-previous()\n+current()\n"
        claim = Finding("R", Severity.MEDIUM, "wrong behavior", "unverified", "app.py", 1,
                        "not present", "", "", call_chain=[{"path": "app.py", "line": 1}],
                        evidence_refs=[{"tool": "read_file", "evidence_id": "x"}])
        outcome = EvidenceFalsifier().verify(claim, parse_unified_diff(line))
        self.assertEqual(outcome.status, "UNCERTAIN")

    def test_same_location_with_rebound_function_or_unrelated_change_is_inconclusive(self):
        changed = example(new=AFTER+"first = replacement\n")
        self.assertFalse(any(d["status"] == "confirmed" for d in
                             inspect_change(changed, DIFF)["decisions"]))
        old = BEFORE + "value = 1\n"
        new = AFTER + "value = 2\n"
        other = "--- a/app/items.py\n+++ b/app/items.py\n@@ -4 +3 @@\n-value = 1\n+value = 2\n"
        self.assertFalse(inspect_change(example(old=old, new=new), other)["decisions"])

    def test_guard_match_does_not_mark_an_unrelated_deletion_reviewed(self):
        old = BEFORE + "timeout = 30\n"
        diff = DIFF.replace("-1,3", "-1,4") + "-timeout = 30\n"
        result = inspect_change(example(old=old), diff)
        self.assertNotIn("app/items.py", result["examined"])

    def test_no_arbitrary_calls_or_reflection_during_source_interpretation(self):
        new = "def first(items):\n    return callback(items)\n"
        decision = inspect_change(example(new=new), DIFF)["decisions"][0]
        self.assertEqual(decision["status"], "needs-review")
        self.assertEqual(decision["reason"], "unsupported-expression")
