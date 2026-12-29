"""Flow evidence from source text only. No checkout code is executed."""

import unittest
from unittest.mock import patch

from evoagent.review import flow


class JavaScriptPathsTests(unittest.TestCase):
    def test_named_import_links_guard_and_returns_to_one_consumer(self):
        sources = {
            "core.ts": (
                "export function normalize(raw: string) {\n"
                "  if (!raw) {\n"
                "    return null;\n"
                "  }\n"
                "  const label = raw.trim();\n"
                "  return label;\n"
                "}"
            ),
            "ui.ts": (
                "import {normalize as read} from './core';\n"
                "export function show(input: string) {\n"
                "  const title = read(input);\n"
                "  return title.length;\n"
                "}\n"
            ),
            "other.ts": "import {normalize} from './core';\nconst alt = normalize('');",
        }
        with patch.object(flow, "_syntax_tree", wraps=flow._syntax_tree) as parse:
            index = flow.build_flow(sources)
            paths = index.paths_for("ui.ts", 4)
            for expected in ("ui.ts:3", "input -> raw", "core.ts:2", "if (!raw)", "true",
                             "return null", "raw.trim()", "return label", "title.length"):
                self.assertIn(expected, paths)
            self.assertNotIn("other.ts", paths)
            self.assertIn(("ui.ts", 4), index.path_sites("core.ts", 3))
            self.assertIn(("core.ts", 3), index.path_sites("ui.ts", 4))
            self.assertIn("title.length", index.paths_for("core.ts", 6))
            self.assertEqual(parse.call_count, len(sources))

    def test_early_return_and_throw_guard_after_fallthrough(self):
        source = (
            "function send(connected, payload) {\n"
            "  if (!connected) return;\n"
            "  if (!payload) {\n"
            "    throw Error('empty');\n"
            "  }\n"
            "  emit(payload);\n"
            "}"
        )
        index = flow.build_flow({"app.js": source})
        paths = index.paths_for("app.js", 6)
        for token in ("if (!connected)", "return;", "if (!payload)", "throw Error", "false", "emit(payload)"):
            self.assertIn(token, paths)

    def test_only_live_branch_can_call_imported_symbol(self):
        index = flow.build_flow({
            "calc.js": "export const double = n => n * 2;",
            "ui.js": (
                "import * as calc from './calc';\n"
                "function go(v) {\n"
                "  if (v) {\n"
                "    return calc.double(v);\n"
                "  } else {\n"
                "    return 0;\n"
                "  }\n"
                "  return calc.double(9);\n"
                "}"
            ),
        })
        self.assertIn("v -> n", index.paths_for("ui.js", 4))
        self.assertIn("n * 2", index.paths_for("ui.js", 4))
        self.assertIn("false", index.paths_for("ui.js", 6))
        dead = index.paths_for("ui.js", 8)
        self.assertIn("unreachable", dead)
        self.assertNotIn("calc.js", dead)
        self.assertNotIn(("ui.js", 8), index.path_sites("calc.js", 1))

    def test_const_argument_binds_only_its_own_formal_uses(self):
        index = flow.build_flow({
            "lib.js": (
                "export default function notify(user, count) {\n"
                "  record(user);\n"
                "  return count + 1;\n"
                "}"
            ),
            "app.js": (
                "import notify from './lib';\n"
                "const who = current();\n"
                "const n = total();\n"
                "const result = notify(who, n);\n"
                "publish(result);"
            ),
        })
        paths = index.paths_for("app.js", 2)
        self.assertIn("who -> user", paths)
        self.assertIn("record(user)", paths)
        self.assertNotIn("count + 1", paths)
        self.assertIn("publish(result)", index.paths_for("lib.js", 3))

    def test_unknown_ambiguous_shadowed_or_type_only_import_does_not_bind(self):
        library = "export function run(x: number) { return x; }"
        for declaration, invocation, extras in (
            ("import {run}", "function f(run) { return run(1); }", {}),
            ("import {run}", "const f = run => run(1);", {}),
            ("import {run}", "run(...items);", {}),
            ("import {run}", "other.run(1);", {}),
            ("import type {run}", "run(1);", {}),
            ("import {run}", "run(1);", {"lib.js": library}),
            ("import {run}", "function f() { const run = local; return run(1); }", {}),
        ):
            with self.subTest(invocation=invocation, declaration=declaration):
                index = flow.build_flow({"lib.ts": library,
                                         "use.ts": f"{declaration} from './lib';\n{invocation}", **extras})
                self.assertNotIn("lib.ts:", index.paths_for("use.ts", 2))
                self.assertFalse(any(path == "lib.ts" for path, _ in index.path_sites("use.ts", 2)))

    def test_literal_false_and_nested_dead_call_do_not_reach_import(self):
        source = (
            "import {run} from './lib';\n"
            "function main() {\n"
            "  if (false) {\n"
            "    run(1);\n"
            "  }\n"
            "  return;\n"
            "  if (enabled) {\n"
            "    run(2);\n"
            "  }\n"
            "}"
        )
        index = flow.build_flow({"lib.js": "export function run(n) { return n; }", "app.js": source})
        for number in (4, 8):
            with self.subTest(number=number):
                self.assertNotIn("lib.js", index.paths_for("app.js", number))
                self.assertNotIn(("app.js", number), index.path_sites("lib.js", 1))

    def test_multiline_const_result_and_argument_are_linked(self):
        index = flow.build_flow({
            "lib.ts": "export function parse(s: string) {\n  return s.trim();\n}",
            "use.ts": (
                "import {parse} from './lib';\n"
                "const input = read();\n"
                "const output =\n"
                "  parse(\n"
                "    input\n"
                "  );\n"
                "show(output);\n"
            ),
        })
        self.assertIn("input -> s", index.paths_for("use.ts", 7))
        self.assertIn("lib.ts:2", index.paths_for("use.ts", 7))
        self.assertIn("input -> s", index.paths_for("use.ts", 2))
        self.assertIn("show(output)", index.paths_for("lib.ts", 2))

    def test_nested_single_statement_branches_and_async_result(self):
        index = flow.build_flow({
            "lib.ts": (
                "export async function read(url: string) {\n"
                "  if (url)\n"
                "    if (ready)\n"
                "      return fetch(url);\n"
                "  return null;\n"
                "}"
            ),
            "use.ts": (
                "import {read} from './lib';\n"
                "async function run(path: string) {\n"
                "  const result = await read(path);\n"
                "  return result.status;\n"
                "}\n"
                "const promise = read('/');\n"
            ),
        })
        paths = index.paths_for("use.ts", 4)
        for expected in ("if (url)", "if (ready)", "fetch(url)", "return null", "result.status"):
            self.assertIn(expected, paths)
        self.assertNotIn("fetch(url)", index.paths_for("use.ts", 6))

    def test_alias_and_shadowing_do_not_leak_out_of_block(self):
        index = flow.build_flow({
            "lib.js": "export function get() { return 0; }",
            "app.js": (
                "import {get} from './lib';\n"
                "function go() {\n"
                "  if (flag) {\n"
                "    const item = get();\n"
                "  }\n"
                "  return item;\n"
                "}"
            ),
        })
        self.assertNotIn("lib.js", index.paths_for("app.js", 6))

    def test_guard_applies_to_nested_call_in_try_block(self):
        source = (
            "function save(ready) {\n"
            "  if (!ready) return;\n"
            "  try {\n"
            "    persist();\n"
            "  } catch (error) {\n"
            "    report(error);\n"
            "  }\n"
            "}"
        )
        index = flow.build_flow({"lib.ts": source})
        paths = index.paths_for("lib.ts", 4)
        self.assertIn("if (!ready)", paths)
        self.assertIn("false", paths)
        self.assertIn("persist()", paths)
