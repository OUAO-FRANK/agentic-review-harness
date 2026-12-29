"""Static JS/TS import evidence, using real source line numbers throughout."""

import unittest

from evoagent.review.flow import build_flow
from evoagent.review import context


class CrossLanguageFlowTests(unittest.TestCase):
    def test_snapshot_and_references_use_the_same_source_path_policy(self):
        for path in ("styles/theme.scss", ".github/workflows/build.yml", ".github/workflows/release.yaml",
                     "config.yml", "page.html", "api.cjs", "app.mts", "lib.cts", "settings.kts"):
            self.assertTrue(context.is_source_path(path), path)
        for path in ("build/code.ts", "vendor/pkg.cs", "generated.py", ".local/setup.yml", ".github/config.yaml",
                     ".github/workflows/.local/run.yml", ".github/workflows/src.py", "tokens.json", "out.bin"):
            self.assertFalse(context.is_source_path(path), path)

    def test_named_aliases_connect_failure_path_and_result_consumer_both_ways(self):
        sources = {
            "pkg/views/page.tsx": (
                "import { convert as read } from '../service';\n"
                "export function page(input: string) {\n"
                "  try {\n"
                "    const current = read(input);\n"
                "    const label = current.trim();\n"
                "    return <span>{label}</span>;\n"
                "  } catch (err) {\n"
                "    return <span>unavailable</span>;\n"
                "  }\n"
                "}\n"
            ),
            "pkg/service.ts": (
                "function normalize(value: string) {\n"
                "  if (!value) {\n"
                "    throw Error('missing');\n"
                "  }\n"
                "  return value.toUpperCase();\n"
                "}\n"
                "export {normalize as convert};\n"
            ),
            "other.ts": "export function convert() { return 'unrelated'; }\n",
        }
        index = build_flow(sources)
        forward = index.context("pkg/views/page.tsx", 5)
        for marker in ("pkg/service.ts:1", "if (!value)", "throw Error('missing')",
                       "value.toUpperCase()", "catch (err)", "unavailable", "convert as read"):
            self.assertIn(marker, forward)
        self.assertNotIn("other.ts:", forward)
        reverse = index.context("pkg/service.ts", 5)
        for marker in ("read(input)", "current.trim()", "return <span>{label}"):
            self.assertIn(marker, reverse)

    def test_named_arrow_and_index_module_reach_the_callee(self):
        index = build_flow({
            "client.js": "import {double} from './calc';\nconst total = double(12);\nshow(total);\n",
            "calc/index.js": "export const double = x => {\n  if (!x) return 0;\n  return x * 2;\n};\n",
        })
        context = index.context("client.js", 3)
        self.assertIn("calc/index.js:2", context)
        self.assertIn("return x * 2;", context)

    def test_early_return_and_handler_are_not_limited_to_five_lines(self):
        index = build_flow({"src.ts": (
            "function execute(enabled: boolean) {\n"
            "  if (!enabled) return;\n"
            "  try {\n"
            + "\n" * 10
            + "    consume();\n"
            + "\n" * 8
            + "  } catch (error) { throw error; }\n"
            "}\n"
            "function unrelated() { throw Error('absent'); }"
        )})
        context = index.context("src.ts", 14)
        self.assertIn("if (!enabled)", context)
        self.assertIn("catch (error)", context)
        self.assertNotIn("unrelated", context)

    def test_named_import_requires_an_unambiguous_runtime_binding(self):
        source = "export function read() { return 2; }"
        for before, call, extra in (
            ("import {read} from './a';", "function demo(read) { return read(); }", {}),
            ("import {read} from './a';", "function f(){const read = local; return read();}", {}),
            ("import {read} from './a';", "obj.read();", {}),
            ("import {read} from './a';", "const callback = read => read(1);", {}),
            ("import {read} from './a';", "const cb = function read() { return read(); };", {}),
            ("import {read} from './a';", "import {read} from './b'; read();", {"b.ts": source}),
            ("import {read} from './a';", "// read()\nconst s = 'read()';", {}),
            ("import {read} from './a';", "read();", {"a.js": source}),
            ("import {read} from 'a';", "read();", {}),
            ("import type {read} from './a';", "read();", {}),
            ("import {type read} from './a';", "read();", {}),
            ("import {read} from './a';", "read();", {"a.ts": "function read(){return 1;}"}),
            ("import {read} from './a';", "read();", {"a.ts": "export default function read(){}"}),
            ("import {read} from './a';", "read();", {"a.ts": "export function read( {"}),
        ):
            with self.subTest(before=before, call=call, extra=extra):
                index = build_flow({"a.ts": source, "main.ts": before + "\n" + call, **extra})
                self.assertNotIn("a.ts:", index.context("main.ts", 2))
                self.assertNotIn("main.ts:", index.context("a.ts", 1))
                self.assertNotIn("b.ts:", index.context("main.ts", 2))

    def test_explicit_extension_is_not_ambiguous(self):
        index = build_flow({
            "main.js": "import {read} from './a.js';\nread();",
            "a.js": "export function read(){ return 1; }",
            "a.ts": "export function read(){ return 2; }",
        })
        evidence = index.context("main.js", 2)
        self.assertIn("a.js:", evidence)
        self.assertNotIn("a.ts:", evidence)

    def test_default_and_namespace_imports_respect_outer_shadowing(self):
        for declaration, read in (("import read from './data'", "read"),
                                  ("import * as store from './data'", "store.read")):
            with self.subTest(declaration=declaration):
                prefix = "default " if read == "read" else ""
                index = build_flow({
                    "data.js": f"export {prefix}function read() {{\n  return 6;\n}}",
                    "screen.js": f"{declaration};\nfunction screen() {{ return {read}(); }}",
                    "shadow.js": f"{declaration};\nfunction outer(read, store) {{ return () => {read}(); }}",
                })
                self.assertIn(("data.js", 2), list(index.sites("screen.js", 2)))
                self.assertNotIn("shadow.js:", index.context("data.js", 2))

    def test_explicit_cross_file_paths_with_real_coordinates(self):
        cases = [
            ("lib/Price.java", "package lib;\npublic class Price {\n public static int total() {\n"
             "  return 7;\n }\n}", "screen/View.java",
             "package screen;\nimport lib.Price;\nclass View {\n int render() {\n"
             "  int due = Price.total();\n  return due;\n }\n}"),
            ("lib/Price.java", "package lib;\npublic class Price {\n public int total() {\n"
             "  return 7;\n }\n}", "screen/View.java",
             "package screen;\nimport lib.Price;\nclass View {\n int render(Price service) {\n"
             "  int due = service.total();\n  return due;\n }\n}"),
            ("lib/Price.kt", "package lib\n\nfun total(): Int {\n return 7\n}", "view.kt",
             "package screen\nimport lib.total as cost\n\nfun render(): Int {\n val due = cost()\n return due\n}"),
            ("lib/Price.kt", "package lib\nobject Price {\n fun total(): Int {\n  return 7\n }\n}", "view.kt",
             "package screen\nimport lib.Price\n\nfun render(): Int {\n val due = Price.total()\n return due\n}"),
            ("lib/Price.cs", "namespace Lib;\npublic class Price {\n public static int Total() {\n"
             "  return 7;\n }\n}", "view.cs", "using Lib;\nnamespace Screen;\nclass View {\n int Render() {\n"
             "  int due = Price.Total();\n  return due;\n }\n}"),
            ("lib/price.go", "package lib\n\nfunc Total() int {\n return 7\n}", "screen/view.go",
             'package screen\nimport catalog "example.org/app/lib"\n\nfunc render() int {\n'
             " due := catalog.Total()\n return due\n}"),
            ("lib/price.go", "package lib\n\nfunc Total() int {\n return 7\n}", "lib/view.go",
             "package lib\n\n\nfunc render() int {\n due := Total()\n return due\n}"),
            ("lib/price.php", "<?php\nnamespace Lib;\nfunction total() {\n return 7;\n}", "screen/view.php",
             "<?php\nnamespace Screen;\nuse function Lib\\total as cost;\nfunction render() {\n"
             " $due = cost();\n return $due;\n}"),
            ("lib/Price.swift", "struct Price {\n\n static func total() -> Int {\n  return 7\n }\n}", "view.swift",
             "struct View {\n\n\n func render() -> Int {\n  let due = Price.total()\n  return due\n }\n}"),
        ]
        for target, library, caller, screen in cases:
            with self.subTest(target=target, caller=screen):
                index = build_flow({caller: screen, target: library})
                self.assertIn((target, 4), list(index.sites(caller, 6)))
                self.assertIn((caller, 6), list(index.sites(target, 4)))

    def test_ambiguous_foreign_names_unknown_receivers_and_comments_stay_local(self):
        library = "package lib;\npublic class Price {\n public static int total() { return 7; }\n}"
        for call, extra in (
            ("Price.total()", {"other/Price.java": library}),
            ("other.total()", {}),
            ("\"Price.total()\"", {}),
            ("0 /* Price.total() */", {}),
            ("Price.total()", {"lib/Price.java": library[:-1] + " public int total(int n) {return n;} }"}),
            ("Price.total()", {"lib/Price.java": library.replace("package lib", "package other")}),
        ):
            with self.subTest(call=call, extra=extra):
                index = build_flow({
                    "main.java": "package app;\nimport lib.Price;\nclass Main {\n"
                                 f" Object run() {{ return {call}; }}\n}}",
                    "lib/Price.java": library,
                    **extra,
                })
                self.assertNotIn("Price.java:", index.context("main.java", 4))

    def test_go_parameter_shadows_package_and_repeated_package_names_do_not_leak(self):
        index = build_flow({
            "a/lib/price.go": "package lib\nfunc Price() int {return 4}\n",
            "b/lib/price.go": "package lib\nfunc Price() int {return 8}\n",
            "main.go": 'package main\nimport "example.org/a/lib"\nfunc view() int { return lib.Price() }\n',
            "shadow.go": 'package main\nimport "example.org/a/lib"\nfunc view2(lib Foo) int { return lib.Price() }\n',
        })
        self.assertIn("a/lib/price.go:", index.context("main.go", 3))
        self.assertNotIn("b/lib/price.go:", index.context("main.go", 3))
        self.assertNotIn("shadow.go:", index.context("a/lib/price.go", 2))

    def test_expression_body_and_import_aliases_work_without_braces(self):
        index = build_flow({
            "data.kt": "package data\nfun version() = 42\n",
            "view.kt": "package ui\nimport data.version as read\nfun caption() = read()\n",
        })
        self.assertIn(("data.kt", 2), list(index.sites("view.kt", 3)))

    def test_long_typed_method_keeps_final_result_and_reverse_caller(self):
        index = build_flow({
            "catalog.cs": "namespace Shop {\nclass Catalog {\n public static int Get() {\n"
                          + "  n += 1;\n" * 45 + "  return n;\n }\n}\n}",
            "view.cs": "using static Shop.Catalog;\nclass View {\n int Price() => Get();\n}",
        })
        self.assertIn(("catalog.cs", 49), list(index.sites("view.cs", 3)))
        self.assertIn(("view.cs", 3), list(index.sites("catalog.cs", 49)))
        self.assertTrue(all(len(destinations) <= 24 for destinations in index.links.values()))

    def test_local_alias_and_method_rebinding_does_not_trigger_an_import(self):
        for caller in (
            "fun display(total: () -> Int): Int {\n return total()\n}",
            "fun display(): Int {\n val total = { 2 }\n return total()\n}",
        ):
            with self.subTest(caller=caller):
                index = build_flow({
                    "data.kt": "package data\nfun total(): Int { return 42 }\n",
                    "view.kt": "package view\nimport data.total\n" + caller,
                })
                self.assertNotIn("view.kt:", index.context("data.kt", 2))
