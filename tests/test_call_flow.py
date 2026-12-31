"""Trace immutable Python source as data, without importing any fixture code."""
import json
import unittest

from evoagent.review.behavior import inspect_change
from evoagent.review.references import SourceQueries
from evoagent.review.snapshot import Snapshot


PATH = "shop/rate.py"
OLD = "def price(n):\n    return n + 1\n"
NEW = OLD.replace("+", "-")
DIFF = "--- a/shop/rate.py\n+++ b/shop/rate.py\n@@ -2 +2 @@\n-    return n + 1\n+    return n - 1\n"
MAIN = "from .invoice import total\nassert total(2) == 3\n"
IMPORT = "from .rate import price\n"


def review(main=MAIN, wrapper=None, *, other=None, limit=64):
    files = {"shop/test_checkout.py": main, **(other or {})}
    if wrapper:
        files["shop/invoice.py"] = wrapper
    snapshot = Snapshot("git", "a"*40, "b"*40, {**files, PATH: OLD}, {**files, PATH: NEW}, ())
    return inspect_change(snapshot, DIFF, limit=limit)


class CallFlowTests(unittest.TestCase):
    def test_result_reaches_assertion_via_an_alias_and_reversed_operands(self):
        main = IMPORT + "fetch = price\nactual = fetch(2)\ncopy = actual\nassert 3 == copy\n"
        decision, = review(main)["decisions"]
        self.assertEqual(decision["status"], "confirmed")
        proof = decision["witness"]
        self.assertEqual(proof["caller"]["line"], 3)
        self.assertEqual(proof["consumer"]["line"], 5)
        self.assertEqual(proof["expected"], 3)

    def test_across_modules_arguments_and_result_take_opposite_paths(self):
        main = ("from . import invoice as api\n"
                "def test_cost():\n    calc = api.total\n    cost = calc([3])\n"
                "    observed = 30 - cost\n    assert observed == 14\n")
        wrapper = ("from .adapter import adjust as convert\n"
                   "def total(batch):\n    if not batch: return 0\n    selected = batch[0]\n"
                   "    raw = convert(selected)\n    result = raw * 2\n    return result\n")
        adapter = ("import shop.rate as rates\nfetch = rates.price\n"
                   "def adjust(x):\n    inner = fetch(x * 2)\n    return inner + 1\n")
        result = review(main, wrapper, other={"shop/adapter.py": adapter})
        decision, = result["decisions"]
        self.assertEqual(decision["status"], "confirmed")
        proof = decision["witness"]
        self.assertEqual(proof["args"], [6])
        self.assertEqual(proof["entry_args"], [[3]])
        self.assertEqual([(h["line"], h["return_line"]) for h in proof["via"]], [(5, 7), (4, 5)])
        self.assertEqual(proof["via"][0]["branches"], [{"line": 3, "taken": False}])
        self.assertEqual(proof["before"]["raw_value"], 7)
        self.assertEqual(proof["before"]["value"], 14)
        self.assertEqual(proof["after"]["value"], 18)
        self.assertEqual(proof["consumer"]["line"], 6)
        self.assertEqual(result["llm_calls"], 0)
        json.dumps(result)
        self.assertFalse(review(main, wrapper, other={"shop/adapter.py": adapter}, limit=3)["decisions"])

    def test_assertion_is_about_the_consumer_not_the_wrapped_value(self):
        wrapper = IMPORT + "def total(n):\n    answer = price(n)\n    return answer * 0\n"
        decision, = review(MAIN.replace("== 3", "== 0"), wrapper)["decisions"]
        self.assertEqual(decision["status"], "refuted")
        self.assertEqual(decision["witness"]["after"]["value"], 0)
        stale, = review(MAIN, wrapper)["decisions"]
        self.assertEqual(stale["reason"], "baseline-already-failed")

    def test_only_the_taken_branch_supplies_the_returned_value(self):
        wrapper = (IMPORT + "def total(n):\n    if n < 0:\n        return 0\n"
                   "    action = price\n    result = action(n)\n    alias = result\n    return alias\n")
        self.assertEqual(review(MAIN, wrapper)["decisions"][0]["status"], "confirmed")
        self.assertFalse(review(MAIN.replace("total(2)", "total(-1)"), wrapper)["decisions"])
        self.assertFalse(review(MAIN, wrapper.replace("return alias", "return 3"))["decisions"])

    def test_test_functions_are_separate_execution_paths(self):
        main = (IMPORT + "def test_small():\n    value = price(1)\n    assert value == 2\n"
                "def test_large():\n    value = price(10)\n    assert value == 11\n")
        decisions = review(main)["decisions"]
        self.assertEqual([(d["status"], d["witness"]["args"]) for d in decisions],
                         [("confirmed", [1]), ("confirmed", [10])])

    def test_collected_test_uses_the_final_module_namespace(self):
        body = IMPORT + "fetch = price\ndef test_price():\n    assert fetch(2) == 3\n"
        for suffix in ("fetch = replacement\n", "def test_price(): pass\n", "mutate()\n"):
            with self.subTest(suffix=suffix):
                self.assertFalse(review(body + suffix)["decisions"])
        hidden = IMPORT + "if False:\n    def test_price():\n        assert price(2) == 3\n"
        self.assertFalse(any(d["status"] == "confirmed" for d in review(hidden)["decisions"]))

    def test_module_alias_is_bound_on_the_selected_path(self):
        wrapper = ("from . import rate as pricing\ndef total(n):\n"
                   "    source = pricing\n    return source.price(n)\n")
        self.assertEqual(review(MAIN, wrapper)["decisions"][0]["status"], "confirmed")
        rebound = wrapper.replace("return source", "source = n\n    return source")
        self.assertFalse(review(MAIN, rebound)["decisions"])

    def test_a_later_import_replaces_the_alias_for_both_callers_and_wrappers(self):
        prelude = IMPORT + "fetch = price\nfrom .other import alternate as fetch\n"
        extra = {"shop/other.py": "def alternate(n): return 3\n"}
        self.assertFalse(review(prelude + "assert fetch(2) == 3\n", other=extra)["decisions"])
        wrapper = prelude + "def total(n): return fetch(n)\n"
        self.assertFalse(review(MAIN, wrapper, other=extra)["decisions"])
        replaced = IMPORT + "fetch = price\ndef fetch(n): return 3\ndef total(n): return fetch(n)\n"
        self.assertFalse(review(MAIN, replaced)["decisions"])

    def test_consumer_with_unknown_or_out_of_range_arithmetic_is_inconclusive(self):
        for factor in ("None", "9007199254740991"):
            main = IMPORT + f"result = price(2) * {factor}\nassert result == 3\n"
            self.assertFalse(any(d["status"] == "confirmed" for d in review(main)["decisions"]))

    def test_no_assertion_if_value_is_lost_or_a_side_effect_intervenes(self):
        for end in ("actual = 3\nassert actual == 3", "assert 3 == 3", "assert actual == actual",
                    "touch()\nassert actual == 3", "if False:\n    assert actual == 3",
                    "if unknown:\n    assert actual == 3"):
            with self.subTest(end=end):
                decisions = review(IMPORT + "actual = price(2)\n" + end + "\n")["decisions"]
                self.assertFalse(any(d["status"] == "confirmed" for d in decisions))

    def test_rebound_ambiguous_or_unsupported_edges_do_not_create_evidence(self):
        for body in ("invoke = price\n    invoke = other\n    return invoke(n)",
                     "return price(n)\n    price = patch",
                     "first = price(n)\n    mutate()\n    return first",
                     "x = price(n)\n    return price(x)",
                     "if external:\n        return price(n)\n    return 3"):
            with self.subTest(body=body):
                self.assertFalse(review(MAIN, IMPORT + "def total(n):\n    " + body + "\n")["decisions"])
        for prelude in ("from .rate import price as compute\ncompute = replacement\n",
                        "from .rate import price as compute\nfrom .other import price as compute\n",
                        "from ..shop.rate import price as compute\n"):
            with self.subTest(prelude=prelude):
                self.assertFalse(review(prelude + "assert compute(2) == 3\n")["decisions"])
        self.assertFalse(review(IMPORT + "assert price(2) == 3\n",
                                other={"shop/rate/__init__.py": OLD})["decisions"])

    def test_lookup_keeps_a_serializable_projection_without_changing_raw_args(self):
        caller = IMPORT + "subtotal = price(2)\nassert subtotal + 2 == 5\n"
        index = SourceQueries({PATH: OLD, "shop/check.py": caller})
        call, = index.lookup("example", PATH, "price", "callers")["items"]
        self.assertEqual(call["args"], [2])
        self.assertEqual(call["expected"], 5)
        self.assertEqual(call["consumer"], {"path": "shop/check.py", "line": 3, "kind": "assert"})
        json.dumps(call)
