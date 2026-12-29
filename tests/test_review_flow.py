"""Offline checks for source-backed flow context. No repository code is executed."""

import ast
import unittest
from unittest.mock import patch

from evoagent.review.flow import build_flow


class ReviewFlowTests(unittest.TestCase):
    def test_nested_call_respects_enclosing_parameter_local_and_import(self):
        for parent in (
            "def render(show):",
            "def render():\n    show = local",
            "def render():\n    from other import show",
        ):
            with self.subTest(parent=parent):
                index = build_flow({
                    "ui.py": "def show(): return 1",
                    "main.py": "from ui import show\n" + parent + "\n    def inner():\n        return show()",
                })
                self.assertNotIn("main.py:", index.context("ui.py", 1))

    def test_lexical_shadowing_does_not_hide_an_import_in_a_sibling_scope(self):
        index = build_flow({
            "ui.py": "def show(): return 1",
            "main.py": (
                "from ui import show\n"
                "def one(show):\n"
                "    def inner(): return show()\n"
                "def two():\n"
                "    def inner(): return show()\n"
            ),
        })
        self.assertIn(("main.py", 5), index.links["ui.py", 1])
        self.assertNotIn(("main.py", 3), index.links["ui.py", 1])

    def test_exception_target_and_shadowed_closure_do_not_resolve_module_import(self):
        index = build_flow({
            "ui.py": "def show(): return 1",
            "main.py": (
                "from ui import show\n"
                "def render():\n"
                "    try: read()\n"
                "    except LookupError as show:\n"
                "        def inner(): return show()\n"
                "        return inner()\n"
            ),
        })
        self.assertNotIn("main.py:", index.context("ui.py", 1))

    def test_walks_both_ways_across_import_alias_and_return_consumption(self):
        sources = {
            "pkg/data.py": (
                "def decode(raw):\n"
                "    if not raw:\n"
                "        return None\n"
                "    normalized = raw.strip()\n"
                "    return normalized\n"
            ),
            "pkg/view.py": (
                "from .data import decode as read\n"
                "def display(payload):\n"
                "    current = read(payload)\n"
                "    name = current.upper()\n"
                "    return name\n"
            ),
            "other.py": "def decode(raw):\n    return 'unrelated'\n",
        }
        with patch("ast.parse", wraps=ast.parse) as parse:
            index = build_flow(sources)
            for _ in range(2):
                caller = index.context("pkg/view.py", 4)
                self.assertIn("pkg/data.py:1 def decode(raw):", caller)
                self.assertIn("pkg/data.py:3         return None", caller)
                self.assertIn("pkg/view.py:3     current = read(payload)", caller)
                self.assertNotIn("other.py:", caller)
                callee = index.context("pkg/data.py", 4)
                self.assertIn("pkg/view.py:4     name = current.upper()", callee)
                self.assertIn("pkg/data.py:2     if not raw:", callee)
            self.assertEqual(parse.call_count, len(sources))

    def test_module_alias_relative_module_and_qualified_import(self):
        index = build_flow({
            "src/pkg/billing.py": "def cost(units):\n    return units + 2\n",
            "src/pkg/view.py": "from . import billing as b\nprint(b.cost(1))\n",
            "report.py": "import pkg.billing as money\nprint(money.cost(2))\n",
            "cli.py": "import pkg.billing\nprint(pkg.billing.cost(3))\n",
        })
        for filename in ("src/pkg/view.py", "report.py", "cli.py"):
            self.assertIn("src/pkg/billing.py:2     return units + 2", index.context(filename, 2))

    def test_unresolved_shadowed_or_ambiguous_names_do_not_connect(self):
        sources = {
            "service.py": "def calculate():\n    return 3\n",
            "test.py": (
                "from service import calculate\n"
                "def f(calculate):\n"
                "    return calculate()\n"
                "def g():\n"
                "    calculate = local_impl\n"
                "    return calculate()\n"
                "def h(obj):\n"
                "    return obj.calculate()\n"
            ),
            "consumer.py": "print(calculate())\n",
        }
        index = build_flow(sources)
        self.assertNotIn("test.py:", index.context("service.py", 1))
        self.assertNotIn("consumer.py:", index.context("service.py", 1))
        duplicate = build_flow({
            "ambiguous.py": "def total(): return 1\ndef total(): return 2\n",
            "main.py": "from ambiguous import total\nprint(total())\n",
        })
        self.assertNotIn("ambiguous.py:", duplicate.context("main.py", 2))

    def test_exposes_guard_early_exit_loop_and_handler_without_loading_other_scope(self):
        index = build_flow({"reader.py": (
            "def collect(items):\n"
            "    if not items:\n"
            "        return []\n"
            "    for item in items:\n"
            "        try:\n"
            "            consume(item)\n"
            "        except ValueError:\n"
            "            continue\n"
            "def unrelated(item):\n"
            "    return item\n"
        )})
        context = index.context("reader.py", 6)
        for text in ["if not items:", "return []", "for item in items:", "except ValueError:", "continue"]:
            self.assertIn(text, context)
        self.assertNotIn("reader.py:9 ", context)

    def test_variable_reassignment_replaces_old_unconditional_value(self):
        index = build_flow({"count.py": (
            "def total():\n"
            "    count = 100\n"
            "    count = 2\n"
            "    result = count + 3\n"
            "    return result\n"
        )})
        context = index.context("count.py", 5)
        self.assertIn("count = 2", context)
        self.assertNotIn("count = 100", context)

    def test_keeps_alternative_assignments_from_different_branches(self):
        index = build_flow({"values.py": (
            "def get(enabled):\n"
            "    if enabled:\n"
            "        value = 1\n"
            "    else:\n"
            "        value = 2\n"
            "    return value\n"
        )})
        context = index.context("values.py", 6)
        for text in ["if enabled:", "value = 1", "value = 2"]:
            self.assertIn(text, context)

    def test_non_python_and_broken_python_have_local_evidence_only(self):
        index = build_flow({
            "view.ts": "if (active) {\n  render(item);\n}\n",
            "lib.ts": "export function render(item) {}",
            "broken.py": "def f(:\n    work()\n",
        })
        self.assertIn("view.ts:1 if (active)", index.context("view.ts", 2))
        self.assertNotIn("lib.ts", index.context("view.ts", 2))
        self.assertIn("broken.py:2     work()", index.context("broken.py", 1))

    def test_budget_is_hard_and_keeps_the_anchor_first(self):
        index = build_flow({"main.py": "def f():\n    return 4\n", "huge.swift": "x" * 5000})
        self.assertEqual(index.context("main.py", 2, limit=0), "")
        self.assertEqual(index.context("missing.py", 1), "")
        self.assertEqual(index.context("main.py", 0), "")
        self.assertEqual(index.context("main.py", 3), "")
        self.assertEqual(index.context("main.py", 2, limit=24), "main.py:2     return 4")
        for limit in (1, 8, 12, 100):
            self.assertLessEqual(len(index.context("huge.swift", 1, limit=limit)), limit)

    def test_early_return_path_does_not_reach_later_value_consumers(self):
        index = build_flow({"view.py": (
            "def view(enabled):\n"
            "    if not enabled:\n"
            "        msg = 'invalid'\n"
            "        return 'disabled'\n"
            "    else:\n"
            "        msg = 'ready'\n"
            "    return show(msg)\n"
        )})
        evidence = index.context("view.py", 7)
        self.assertIn("msg = 'ready'", evidence)
        self.assertNotIn("msg = 'invalid'", evidence)

    def test_failed_read_and_finally_paths_reach_consumer(self):
        index = build_flow({"read.py": (
            "def display():\n"
            "    try:\n"
            "        value = read()\n"
            "    except TimeoutError:\n"
            "        report()\n"
            "        value = 'unavailable'\n"
            "    finally:\n"
            "        close()\n"
            "    return format(value)\n"
        )})
        evidence = index.context("read.py", 9)
        for expected in ("value = read()", "except TimeoutError:", "value = 'unavailable'", "close()"):
            self.assertIn(expected, evidence)

    def test_imported_function_is_not_used_after_local_rebinding(self):
        for prefix, invocation in (
            ("from mathlib import total\ntotal = subtotal\n", "print(total())\n"),
            ("from mathlib import total\ndef total(): return 0\n", "print(total())\n"),
            ("from mathlib import total\ndef display():\n", "    from elsewhere import total\n    return total()\n"),
        ):
            with self.subTest(prefix=prefix):
                index = build_flow({
                    "mathlib.py": "def total(): return 1000\n",
                    "display.py": prefix + invocation,
                })
                self.assertNotIn("display.py:", index.context("mathlib.py", 1))

    def test_call_to_effect_only_function_exposes_called_operation(self):
        index = build_flow({
            "db.py": "async def persist():\n    await flush()\n",
            "api.py": "from db import persist\nasync def submit():\n    await persist()\n",
        })
        self.assertIn("db.py:2     await flush()", index.context("api.py", 3))

    def test_snapshot_budget_bounds_large_or_many_files(self):
        sources = {"large.py": "x" * 300_001}
        sources.update({f"case-{i}.js": "run();" for i in range(513)})
        index = build_flow(sources)
        self.assertEqual(index.context("large.py", 1), "")
        self.assertIn("run();", index.context("case-0.js", 1))
        self.assertEqual(index.context("case-512.js", 1), "")

    def test_sites_are_real_unique_bounded_and_ordered(self):
        sources = {
            "convert.py": "def convert(x):\n    return str(x)\n",
            "main.py": "from convert import convert\n" + "print(convert(2))\n" * 250,
        }
        index = build_flow(sources)
        for anchor in (("missing.py", 1), ("main.py", -1), ("main.py", 252), ("main.py", None),
                       ("main.py", True), ("main.py", "2"), (None, 1)):
            self.assertEqual(list(index.sites(*anchor)), [])
        ordered = list(index.sites("convert.py", 1))
        self.assertEqual(ordered[0], ("convert.py", 1))
        self.assertEqual(ordered, list(index.sites("convert.py", 1)))
        self.assertLessEqual(len(ordered), 80)
        self.assertEqual(len(ordered), len(set(ordered)))
        self.assertIn(("main.py", 2), ordered)
        for path, line in ordered:
            self.assertTrue(1 <= line <= len(sources[path].splitlines()))
