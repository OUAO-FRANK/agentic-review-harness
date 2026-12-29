"""Source only. Never run any of the programs under review."""

import unittest

from evoagent.review.flow import build_flow


class PythonPathsTests(unittest.TestCase):
    def test_larger_changed_sources_only_within_snapshot_budget(self):
        sources = {"a.py": "# " + " " * 300_001, "b.py": "# " + " " * 300_001,
                   "c.py": "# " + " " * 512_001}
        self.assertEqual(list(build_flow(sources, changed={"b.py", "c.py"}).lines), ["b.py"])

    def paths(self, sources, path, line, **kwargs):
        index = build_flow(sources)
        return index.paths_for(path, line, **kwargs)

    def test_caller_argument_return_and_later_use_are_tied_to_this_call(self):
        sources = {
            "lib.py": (
                "def scale(amount, *, rate):\n"
                "    if not rate:\n"
                "        return None\n"
                "    return amount * rate\n"
            ),
            "view.py": (
                "from lib import scale as apply\n"
                "def show(raw, factor):\n"
                "    value = apply(raw, rate=factor)\n"
                "    return value + 1\n"
                "def other(x):\n"
                "    return apply(x, rate=0)\n"
            ),
        }
        paths = self.paths(sources, "view.py", 4)
        for token in ("view.py:3", "raw -> amount", "factor -> rate", "lib.py:3", "return None",
                      "lib.py:4", "view.py:4", "value + 1"):
            self.assertIn(token, paths)
        self.assertNotIn("view.py:6", paths)
        self.assertNotIn("factor -> amount", paths)
        self.assertIn("view.py:4", self.paths(sources, "lib.py", 3))

    def test_nested_exits_and_dead_code_cannot_supply_later_value(self):
        sources = {"view.py": (
            "def view(enabled, ready):\n"
            "    value = 4\n"
            "    if enabled:\n"
            "        value = 9\n"
            "        if ready:\n"
            "            return 1\n"
            "        else:\n"
            "            raise ValueError()\n"
            "        value = 99\n"
            "    return value\n"
        )}
        evidence = self.paths(sources, "view.py", 10)
        self.assertIn("value = 4", evidence)
        self.assertIn("if enabled", evidence)
        self.assertIn("false", evidence)
        self.assertNotIn("value = 9", evidence)
        self.assertIn("unreachable", self.paths(sources, "view.py", 9))

    def test_continue_skips_mutation_that_reaches_aggregate(self):
        source = (
            "def total(data):\n"
            "    accepted = []\n"
            "    for item in data:\n"
            "        if item is None:\n"
            "            continue\n"
            "        accepted.append(item)\n"
            "    return len(accepted)\n"
        )
        evidence = self.paths({"a.py": source}, "a.py", 7)
        for token in ("for item in data", "item is None", "continue", "accepted.append(item)", "len(accepted)"):
            self.assertIn(token, evidence)

    def test_explicit_exception_reaches_matching_handler_and_cleanup(self):
        sources = {
            "lib.py": "def check(x):\n    if not x:\n        raise ValueError()\n    return x\n",
            "use.py": (
                "from lib import check\n"
                "def read(raw):\n"
                "    try:\n"
                "        value = check(raw)\n"
                "    except KeyError:\n"
                "        return 'other'\n"
                "    except ValueError:\n"
                "        return None\n"
                "    finally:\n"
                "        close()\n"
            ),
        }
        paths = self.paths(sources, "lib.py", 3)
        for token in ("use.py:4", "except ValueError", "return None", "close()"):
            self.assertIn(token, paths)
        self.assertNotIn("KeyError", paths)

    def test_ambiguous_and_invalid_calls_do_not_bind_parameters(self):
        for code in ("def go(f): return f(2)", "f(1, x=2)", "f(*xs)", "other.f(1)"):
            with self.subTest(code=code):
                paths = self.paths({"lib.py": "def f(x): return x", "use.py": "from lib import f\n" + code},
                                   "use.py", 2)
                self.assertNotIn("lib.py", paths)

    def test_literal_branches_do_not_add_unreachable_calls_or_assignments(self):
        source = (
            "def get():\n"
            "    if True:\n"
            "        item = 1\n"
            "    if False:\n"
            "        item = 2\n"
            "    return item\n"
        )
        paths = self.paths({"test.py": source}, "test.py", 6)
        self.assertIn("item = 1", paths)
        self.assertNotIn("item = 2", paths)

    def test_argument_origin_maps_to_formal_read_without_unrelated_parameter(self):
        sources = {
            "lib.py": (
                "def combine(left, right):\n"
                "    report(left)\n"
                "    return right.strip()\n"
            ),
            "ui.py": (
                "from lib import combine\n"
                "def render():\n"
                "    title = read_title()\n"
                "    body = read_body()\n"
                "    return combine(right=body, left=title)\n"
            ),
        }
        paths = self.paths(sources, "ui.py", 3)
        self.assertIn("title -> left", paths)
        self.assertIn("report(left)", paths)
        self.assertNotIn("right.strip()", paths)
        self.assertIn("body -> right", self.paths(sources, "ui.py", 4))

    def test_unawaited_call_does_not_consume_async_return(self):
        sources = {
            "lib.py": "async def job():\n    return 42\n",
            "run.py": "from lib import job\nasync def go():\n    task = job()\n    return await job()\n",
        }
        self.assertNotIn("return 42", self.paths(sources, "run.py", 3))
        self.assertIn("return 42", self.paths(sources, "run.py", 4))

    def test_finally_return_overrides_try_result(self):
        sources = {
            "lib.py": "def run():\n    try:\n        return 4\n    finally:\n        return 7\n",
            "ui.py": "from lib import run\nvalue = run()\n",
        }
        paths = self.paths(sources, "ui.py", 2)
        self.assertIn("return 7", paths)
        self.assertNotIn("return 4", paths)

    def test_calls_inside_loop_expose_await_and_failure_cleanup(self):
        source = (
            "async def drain(entries):\n"
            "    for entry in entries:\n"
            "        try:\n"
            "            await consume(entry)\n"
            "        except Exception:\n"
            "            entries.remove(entry)\n"
            "        finally:\n"
            "            flush()\n"
        )
        paths = self.paths({"jobs.py": source}, "jobs.py", 4)
        for fact in ("per iteration", "await consume(entry)", "except Exception", "entries.remove", "flush()"):
            self.assertIn(fact, paths)

    def test_break_and_loop_else_produce_distinct_results(self):
        source = (
            "def first(items):\n"
            "    for x in items:\n"
            "        value = x\n"
            "        break\n"
            "        value = 99\n"
            "    else:\n"
            "        value = None\n"
            "    return value\n"
        )
        paths = self.paths({"q.py": source}, "q.py", 8)
        for token in ("value = x", "break", "value = None", "exhausted"):
            self.assertIn(token, paths)
        self.assertNotIn("value = 99", paths)

    def test_no_evidence_for_invalid_anchors_or_over_budget_rows(self):
        index = build_flow({"a.py": "def show(x):\n    return x\n", "bad.py": "def invalid("})
        for site in [("unknown.py", 1), ("a.py", 0), ("a.py", True), ("bad.py", 1), ("a.py", 3)]:
            self.assertEqual(index.paths_for(*site), "")
        for limit in (0, 1, 8, 32, 64):
            self.assertLessEqual(len(index.paths_for("a.py", 2, limit=limit)), limit)

    def test_return_guard_and_argument_condition_cross_the_call_boundary(self):
        sources = {
            "pick.py": "def pick(x):\n    if not x:\n        return None\n    return x[0]\n",
            "main.py": "from pick import pick\ndef use(data):\n    result = pick(data)\n    return result.id\n",
        }
        paths = self.paths(sources, "main.py", 4)
        for token in ("if not x", "true", "return None", "data -> x", "result.id"):
            self.assertIn(token, paths)

    def test_call_to_wrapper_traces_the_inner_return_without_sibling_callsite(self):
        sources = {
            "lib.py": "def fetch():\n    return None\ndef wrapper():\n    data = fetch()\n    return data\n",
            "ui.py": "from lib import wrapper\nitem = wrapper()\nprint(item.title)\n",
            "alt.py": "from lib import fetch\nother = fetch()\n",
        }
        paths = self.paths(sources, "ui.py", 3)
        self.assertIn("lib.py:2 return None", paths)
        self.assertNotIn("alt.py:", paths)

    def test_duplicate_import_alias_cannot_resolve_to_just_one_target(self):
        sources = {
            "a.py": "def f(x): return x\n",
            "b.py": "def g(x): return x\n",
            "use.py": "from a import f as run\nfrom b import g as run\nvalue = run(4)\n",
        }
        paths = self.paths(sources, "use.py", 3)
        self.assertNotIn("b.py:", paths)
        self.assertNotIn("a.py:", paths)

    def test_loop_carries_definition_to_next_iteration_before_overwrite(self):
        source = (
            "def fold(xs):\n"
            "    last = None\n"
            "    for x in xs:\n"
            "        send(last)\n"
            "        last = x\n"
        )
        paths = self.paths({"a.py": source}, "a.py", 4)
        self.assertIn("last = None", paths)
        self.assertIn("last = x", paths)
        self.assertIn("next iteration", paths)

    def test_path_sites_uses_real_path_coordinates_without_fallback_or_self(self):
        sources = {
            "lib.py": "def pick(x):\n    if not x:\n        return None\n    return x[0]\n",
            "app.py": "from lib import pick\nvalue = pick(rows)\nprint(value.title)\n",
            "empty.py": "print(1)\nprint(2)\n",
        }
        index = build_flow(sources)
        points = index.path_sites("app.py", 3)
        self.assertLessEqual(len(points), 12)
        self.assertEqual(len(points), len(set(points)))
        self.assertNotIn(("app.py", 3), points)
        self.assertIn(("app.py", 2), points)
        self.assertIn(("lib.py", 3), points)
        for point in points:
            self.assertIn("%s:%d" % point, index.paths_for("app.py", 3))
        self.assertEqual(index.path_sites("empty.py", 2), [])
        self.assertEqual(index.path_sites("lib.py", True), [])

    def test_same_function_shared_argument_does_not_mix_call_results(self):
        sources = {
            "lib.py": "def one(x):\n    return x.a\ndef two(y):\n    return y.b\n",
            "app.py": (
                "from lib import one, two\n"
                "def show(payload):\n"
                "    first = one(payload)\n"
                "    second = two(payload)\n"
                "    return first\n"
            ),
        }
        paths = self.paths(sources, "app.py", 5)
        self.assertIn("return x.a", paths)
        self.assertNotIn("two(payload)", paths)
        self.assertNotIn("return y.b", paths)

    def test_empty_literal_loop_cannot_supply_new_value(self):
        for empty in ("[]", "()", "''"):
            with self.subTest(empty=empty):
                source = f"value = 0\nfor item in {empty}:\n    value = 1\nprint(value)\n"
                paths = self.paths({"loop.py": source}, "loop.py", 4)
                self.assertIn("value = 0", paths)
                self.assertNotIn("value = 1", paths)
