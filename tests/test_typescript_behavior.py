"""Use a real cross-file assertion as the observation, never a type declaration."""
from pathlib import Path
import tempfile
import unittest

from evoagent.review.behavior import inspect_change
from evoagent.review.policy import Policies
from evoagent.review.snapshot import Snapshot, capture
from test_source_snapshot import History


BEFORE = "export function adjust(amount: number): number { return amount + 1; }\n"
CALLER = """import assert from 'node:assert/strict';
import { adjust as price } from '../src/rates.ts';
assert.equal(price(2), 3);
"""


def result(source=BEFORE, caller=CALLER, *, ext="ts", extra=None, revised=None):
    path = "src/rates." + ext
    test = "test/cart.test." + ext
    changed = revised or source.replace("+ 1", "- 1")
    previous = {path: source, test: caller, **(extra or {})}
    snapshot = Snapshot("git", "a"*40, "b"*40, previous, {**previous, path: changed}, ())
    diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{source}+{changed}"
    return inspect_change(snapshot, diff)


class TypeScriptEvidence(unittest.TestCase):
    def test_typed_call_uses_the_existing_evidence_protocol(self):
        for specifier in ("rates.ts", "rates", "rates.js"):
            with self.subTest(specifier=specifier):
                analysis = result(caller=CALLER.replace("rates.ts", specifier))
                self.assertEqual(analysis["llm_calls"], 0)
                observation, = analysis["decisions"]
                self.assertEqual(observation["status"], "confirmed")
                witness = observation["witness"]
                self.assertEqual((witness["before"]["value"], witness["after"]["value"]), (3, 1))
                self.assertEqual((witness["caller"]["path"], witness["caller"]["line"]), ("test/cart.test.ts", 3))
                self.assertEqual(witness["after"]["path"], "src/rates.ts")
                self.assertEqual(witness["change"]["sha"], "b"*40)
                self.assertEqual(witness["expected"], 3)

    def test_numeric_arrow_and_single_vitest_expectation_under_an_imported_test(self):
        test = """import { expect as verify, it } from 'vitest';
import { adjust } from '../src/rates';
it('keeps the surcharge', () => {
  verify(adjust(2)).toBe(3);
});
"""
        source = "export const adjust = (amount: number): number => (amount + 1);\n"
        issue, = result(source, test)["decisions"]
        self.assertEqual(issue["status"], "confirmed")
        self.assertEqual(issue["witness"]["caller"]["line"], 4)
        passing, = result(source, test, revised=source.replace("amount + 1", "1 + amount"))["decisions"]
        self.assertEqual(passing["reason"], "assertion-still-holds")
        self.assertFalse(result(source, test.replace("vitest", "other"))["decisions"])
        self.assertFalse(result(source, test.replace("() =>", "(verify) =>"))["decisions"])
        self.assertFalse(result(source, test.replace("it('", "it.skip('"))["decisions"])

    def test_type_only_and_ambiguous_imports_cannot_corroborate_a_change(self):
        for test in (CALLER.replace("import {", "import type {"),
                     CALLER.replace("{ adjust", "{ type adjust"),
                     CALLER.replace("import assert", "import type assert"),
                     CALLER.replace("rates.ts", "other.ts"),
                     CALLER.replace("price(2)", "price(loadPrice())")):
            with self.subTest(caller=test):
                self.assertFalse(result(caller=test)["decisions"])
        for specifier in ("rates", "rates.js"):
            ambiguous = result(caller=CALLER.replace("rates.ts", specifier), extra={"src/rates.js": ""})
            self.assertFalse(ambiguous["decisions"])
            self.assertIn("ambiguous-module", ambiguous["gaps"])

    def test_async_or_unknown_signatures_do_not_become_numeric_proof(self):
        for source in (BEFORE.replace("function", "async function"), BEFORE.replace("amount:", "amount?:"),
                       BEFORE.replace("amount: number", "amount: number = 5"),
                       BEFORE.replace("amount: number", "amount: string"),
                       BEFORE.replace("adjust(", "adjust<T>("), BEFORE.replace("export ", "export default ")):
            with self.subTest(source=source):
                self.assertFalse(any(item["status"] == "confirmed" for item in result(source)["decisions"]))
        source = "export async function adjust(amount) { return amount + 1; }\n"
        self.assertFalse(any(d["status"] == "confirmed" for d in result(
            source, CALLER.replace(".ts'", ".js'"), ext="js")["decisions"]))

    def test_rebinding_or_an_extra_statement_cannot_create_an_independent_call(self):
        self.assertFalse(result(caller=CALLER.replace("assert.equal", "price = other; assert.equal"))["decisions"])
        self.assertFalse(result(caller=CALLER.replace("assert.equal", "assert.equal(1, 2); assert.equal"))["decisions"])
        duplicate = "import { other as price } from './other.ts';\n" + CALLER
        analysis = result(caller=duplicate)
        self.assertIn("ambiguous-binding", analysis["gaps"])
        self.assertFalse(analysis["decisions"])

    def test_unsafe_or_signed_zero_arithmetic_cannot_be_rounded_into_evidence(self):
        for arithmetic, expected in (("(amount - 3) * 0", "0"), ("amount * 9007199254740991", "3")):
            with self.subTest(expression=arithmetic):
                source = BEFORE.replace("amount + 1", arithmetic)
                actual = result(source, CALLER.replace(", 3)", f", {expected})"), revised=BEFORE)
                decision, = actual["decisions"]
                self.assertEqual(decision["status"], "needs-review")
                self.assertEqual(decision["reason"], "unsupported-expression")

    def test_committed_mts_caller_is_in_the_pinned_snapshot(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git = History(folder)
        files = {"src/rates.mts": BEFORE, "test/cart.mts": CALLER.replace("rates.ts", "rates.mjs")}
        base = git.commit(**files)
        head = git.commit(**{"src/rates.mts": BEFORE.replace("+ 1", "- 1")})
        policy = Policies({"tenants": {"team": {"repositories": {"org/app": {
            "checkout": str(folder)}}}}}).resolve("team", "org/app")
        diff = git.diff(base, head)
        inputs = capture(policy, diff, base, head)
        self.assertIn("test/cart.mts", inputs.head)
        decision, = inspect_change(inputs, diff)["decisions"]
        self.assertEqual(decision["status"], "confirmed")
        self.assertEqual(decision["witness"]["caller"]["sha"], head)
