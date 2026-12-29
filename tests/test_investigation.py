"""Source-backed discovery requests. No third-party code is run."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from evoagent.review.flow import build_flow
from evoagent.review.recall import review_contracts


def added(path, *lines):
    return f"--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(
        f"+{line}\n" for line in lines
    )


def inspect(file, lines, sources, *replies):
    flow = build_flow({file: "\n".join(lines), **sources})
    client = Mock()
    client.complete_json.side_effect = list(replies)
    with patch("evoagent.review.behavior.snapshot", return_value=flow):
        _, trace = review_contracts(added(file, *lines), client, None, behavioral=True)
    return trace, [c.args[2] for c in client.complete_json.call_args_list]


class InvestigationTests(unittest.TestCase):
    def test_challenge_search_is_independent_of_model_requests(self):
        claim = dict(anchor="A1", title="Value returned unchanged", trigger="23", effect="returns 23",
                     test="expect clamped result", mechanism="logic")
        _, calls = inspect("call.py", ["return cleanPrice(23)"],
                           {"calc.py": "def cleanPrice(price):\n    return min(20, price)"},
                           {"findings": [claim]}, {"decisions": []})
        self.assertIn("calc.py:2", calls[1])
        self.assertIn("return min(20, price)", calls[1])

    def test_scoped_checks_for_delivery_conversion_and_observer_failures(self):
        for operation, check in (("await client.send(message)", "slow recipient"),
                                 ("let key = index as u8;", "conversion before"),
                                 ("sort -V <versions", "unsupported option")):
            _, calls = inspect("src/input.sh", [operation], {}, {"findings": []})
            self.assertIn(check, calls[0])

    def test_nullable_model_and_static_replay_share_one_cause_across_taxonomies(self):
        unit = ["def read(data):", "    return data.get('item', {}).get('label')"]
        claim = dict(anchor="A2", title="Null item", trigger="explicit None",
                     effect="AttributeError from the lookup", test="expect None", mechanism="boundary")
        trace, _ = inspect("cart.py", unit, {}, {"findings": [claim]}, {"decisions": []})
        self.assertEqual(len(trace["drafts"]), 1)

    def test_a_renamed_private_declaration_alone_cannot_prove_a_broken_consumer(self):
        patch_text = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-def _internal():\n+def current():\n"
        proposal = dict(anchor="A1", title="Rename breaks imports", mechanism="compatibility",
                        trigger="import _internal", effect="ImportError", test="imports succeed")
        approval = dict(index=0, source="D1", quote="def _internal():", reason="Previous name went away",
                        verdict="supported", introduced=True, reachable=True, violated=True,
                        actual="ImportError", expected="import succeeds")
        client = Mock()
        client.complete_json.side_effect = [{"findings": [proposal]}, {"decisions": [approval]}]
        found, trace = review_contracts(patch_text, client, None, behavioral=True)
        self.assertFalse(found)
        self.assertEqual(trace["decisions"][0]["verdict"], "unproven")

    def test_a_nested_string_check_cannot_prove_the_outer_condition_accepts_empty_input(self):
        unit = ["function display(row) {", "  if (row.value) {",
                '    if (typeof row.value === "string") return row.value;',
                "    return JSON.stringify(row.value);", "  }", "  return JSON.stringify(row);", "}"]
        wrong = dict(index=0, source="A3", quote=unit[2].strip(), verdict="contradicted", introduced=True,
                     reachable=False, violated=False, reason="The inner guard handles the empty string",
                     actual="empty string", expected="empty string")
        positive = dict(index=0, source="A6", quote=unit[5].strip(), verdict="supported", introduced=True,
                        reachable=True, violated=True, reason="The outer guard skips the string handler",
                        actual="serialized wrapper", expected="empty string")
        trace, calls = inspect("fmt.ts", unit, {}, {"findings": []},
                               {"decisions": [wrong]}, {"decisions": [positive]})
        self.assertEqual(len(calls), 3)
        self.assertIn("unreachable", calls[2])
        self.assertEqual(trace["decisions"][0]["verdict"], "supported")
        trace, _ = inspect("fmt.ts", unit, {}, {"findings": []},
                           {"decisions": [wrong]}, {"decisions": [wrong]})
        self.assertEqual(trace["decisions"][0]["verdict"], "unproven")
        self.assertEqual(len(trace["manual_review"]), 1)

    def test_repeated_setup_has_to_reach_the_actual_subscription_and_disposer(self):
        service = ("export class Watcher {\n  start(stream) {\n"
                   "    this.disposers.push(\n      stream.subscribe(update),\n    );\n  }\n"
                   "  destroy() {\n    this.disposers.forEach(fn => fn());\n  }\n}\n"
                   "export const watcher = new Watcher();")
        unit = ["import { watcher } from './lib';", "export function restart(events) {",
                "  watcher.start(events);", "}"]
        trace, calls = inspect("page.ts", unit, {"lib.ts": service}, {"findings": []}, {"decisions": []})
        self.assertEqual([d["origin"] for d in trace["drafts"]], ["subscription"])
        self.assertIn("stream.subscribe", calls[1])
        self.assertIn("disposers.forEach", calls[1])
        unit.insert(2, "  watcher.destroy();")
        trace, _ = inspect("page.ts", unit, {"lib.ts": service}, {"findings": []})
        self.assertFalse(trace["drafts"])

    def test_output_write_can_start_an_independent_investigation(self):
        unit = ["async function unpack(pkg) {", "  const folder = join(tmpdir(), pkg.name);",
                "  const dest = resolve(folder, pkg.path);", "  await writeFile(dest, pkg.text);", "}"]
        trace, calls = inspect("save.ts", unit, {}, {"findings": []}, {"decisions": []})
        self.assertEqual([d["origin"] for d in trace["drafts"]], ["shared-output"])
        self.assertIn("content-one", calls[1])
        self.assertIn("content-two", calls[1])
        self.assertIn("writeFile", calls[1])
        unit[1] = "  const folder = await mkdtemp(pkg.name);"
        trace, _ = inspect("save.ts", unit, {}, {"findings": []})
        self.assertFalse(trace["drafts"])

    def test_feedback_cannot_spend_another_slot_on_a_reworded_failure(self):
        claim = dict(anchor="A1", title="Empty result", trigger="zero", effect="empty", test="returns zero",
                     mechanism="logic")
        trace, _ = inspect("ui.py", ["return readPrice()"], {"data.py": "def readPrice(): pass"},
                           {"findings": [claim], "lookups": [{"anchor": "A1", "symbol": "readPrice"}]},
                           {"findings": [dict(claim, effect="missing result"), dict(claim, mechanism="race",
                                          trigger="concurrent update", effect="stale result")]}, {"decisions": []})
        self.assertEqual([d["mechanism"] for d in trace["drafts"]], ["logic", "race"])
        self.assertEqual(trace["duplicates"], 1)

    def test_uncovered_formatter_input_compares_like_typed_payloads(self):
        lines = ["function display(record) {", "  if (record.value) {",
                 '    if (typeof record.value === "string") return record.value;',
                 "    return JSON.stringify(record.value);", "  }", "  return JSON.stringify(record);", "}"]
        trace, calls = inspect("ui.ts", lines, {}, {"findings": []}, {"decisions": []})
        self.assertEqual([d["origin"] for d in trace["drafts"]], ["unwrapping"])
        self.assertIn("empty string", calls[1])
        self.assertIn("typeof record.value", calls[1])
        self.assertEqual(len(trace["manual_review"]), 1)
        lines[1] = "  if (record.value !== undefined) {"
        trace, _ = inspect("ui.ts", lines, {}, {"findings": []})
        self.assertFalse(trace["drafts"])

    def test_unproven_sibling_validation_needs_explicit_second_vote(self):
        lines = ["- name: Validate versions", "  run: |", '    node -e "if (!a.version) throw Error()"',
                 '    node -e "console.log(b.version)"']
        vote = dict(index=0, source="A3", quote=lines[2].strip(), reason="Only a is checked",
                    introduced=True, reachable=True, violated=True, actual="exit 0", expected="exit 1")
        trace, calls = inspect("ci.yaml", lines, {}, {"findings": []},
                               {"decisions": [dict(vote, verdict="unproven")]},
                               {"decisions": [dict(vote, verdict="supported")]})
        self.assertEqual(len(calls), 3)
        self.assertEqual(trace["decisions"][0]["prior"]["verdict"], "unproven")
        self.assertEqual(trace["decisions"][0]["verdict"], "supported")
        self.assertIn("Validate versions", calls[2])

    def test_small_dependency_changes_are_reviewed_but_bulk_lock_diffs_stay_explicit(self):
        lines = ['"widget": "1.2.3"']
        trace, calls = inspect("package-lock.json", lines, {}, {"findings": []})
        self.assertEqual(trace["coverage"]["assigned"], 1)
        self.assertIn("widget", calls[0])
        for name, rows in (("vendor/package-lock.json", lines), ("yarn.lock", lines * 300)):
            trace, calls = inspect(name, rows, {})
            self.assertEqual(trace["coverage"]["excluded"], len(rows))
            self.assertFalse(calls)

    def test_missing_and_explicit_null_are_independent_empty_first_pass_probes(self):
        lines = ["def amount(row):", "    return row.get('item', {}).get('cost')"]
        trace, calls = inspect("app.py", lines, {}, {"findings": []}, {"decisions": []})
        self.assertEqual(trace["drafts"][0]["origin"], "nullable")
        self.assertIn("AttributeError", calls[1])
        self.assertEqual(len(trace["manual_review"]), 1)
        for expr in ("(row.get('item') or {}).get('cost')", "'x.get(1, {}).get(2)'"):
            trace, _ = inspect("app.py", ["return " + expr], {}, {"findings": []})
            self.assertFalse(trace["drafts"])

    def test_asymmetric_validation_creates_a_checkable_comparison_not_a_release(self):
        lines = ["- name: Validate outputs", "  run: |",
                 '    node -e "if (!foo.version) throw Error()"',
                 '    node -e "console.log(other.version)"']
        trace, calls = inspect("ci.yml", lines, {}, {"findings": []}, {"decisions": []})
        self.assertEqual(trace["drafts"][0]["origin"], "unchecked")
        self.assertIn("foo.version", calls[1])
        self.assertEqual(len(trace["manual_review"]), 1)
        lines[3] = '    node -e "if (!other.version) throw Error(); console.log(other.version)"'
        trace, _ = inspect("ci.yml", lines, {}, {"findings": []})
        self.assertFalse(trace["drafts"])

    def test_valid_lookup_does_not_reissue_a_duplicate_candidate(self):
        claim = dict(anchor="A1", title="Missing", trigger="x", effect="y", test="expect x")
        trace, calls = inspect("call.py", ["return currentRate()"], {"calc.py": "def currentRate(): pass"},
                               {"findings": [claim], "lookups": [{"anchor": "A1", "symbol": "currentRate"}]},
                               {"findings": [claim]}, {"decisions": []})
        self.assertEqual(len(trace["drafts"]), 1)
        self.assertEqual(trace["duplicates"], 1)
        self.assertEqual(len(calls), 3)

    def test_checkout_prioritizes_scripts_imports_and_build_runtime_over_filler(self):
        from evoagent.review.behavior import snapshot
        with TemporaryDirectory() as folder:
            root = Path(folder)
            files = {
                "app.ts": 'import { work } from "./zz";',
                "zz.ts": "export function work() {}",
                "ci.yml": "run: bash jobs/update.sh",
                "jobs/update.sh": "node -e 'console.log(pkg.value)'",
                "Dockerfile": "FROM node:22\nRUN setup",
                "package.json": '{"engines":{"node":">=20"}}',
            }
            for name, data in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data, encoding="utf8")
            order = [*(f"f{i}.py" for i in range(512)), *files]
            entries = "".join(f"100644 blob 0\t{f}\0" for f in order).encode()
            def read(root, path):
                return files.get(path, "x = 1")
            with patch("evoagent.review.behavior.subprocess.check_output", return_value=entries), \
                    patch("evoagent.review.behavior.read_repository_source", side_effect=read), \
                    patch.object(Path, "stat", return_value=Mock(st_size=20)):
                flow = snapshot(root, ["app.ts", "ci.yml"], [])
        self.assertLessEqual(len(flow.lines), 512)
        self.assertEqual(set(files) - flow.lines.keys(), set())

    def test_live_request_reads_the_actual_definition_and_uses_it_before_voting(self):
        request = {"anchor": "A1", "symbol": "loadPrice"}
        claim = dict(anchor="A1", title="None leaks", trigger="absent", effect="None + 1",
                     test="expect zero", fix="guard None")
        trace, calls = inspect(
            "cart.py", ["return loadPrice() + 1"],
            {"data.py": "def loadPrice():\n    return None"},
            {"findings": [], "lookups": [request, request]}, {"findings": [claim], "lookups": [request]},
            {"decisions": []},
        )
        self.assertEqual(len(calls), 3)
        self.assertIn("data.py:2", calls[1])
        self.assertIn("return None", calls[1])
        self.assertEqual(len(trace["lookups"]), 1)
        self.assertEqual(trace["drafts"][0]["origin"], "investigation")
        self.assertEqual(trace["coverage"]["assigned"], 1)

    def test_an_unresolved_symbol_is_not_evidence_or_a_new_attempt(self):
        trace, calls = inspect("app.py", ["return noSuchFunction()"], {}, {
            "findings": [], "lookups": [{"anchor": "A1", "symbol": "noSuchFunction"}],
        })
        self.assertEqual(len(calls), 1)
        self.assertEqual(trace["lookups"][0]["matches"], 0)

    def test_unrelated_identifiers_bad_anchors_and_non_literal_queries_are_rejected(self):
        trace, calls = inspect("app.py", ["return priceTotal()"], {"other.py": "def unrelated(): pass"}, {
            "findings": [], "lookups": [
                {"anchor": "A2", "symbol": "priceTotal"}, {"anchor": "A1", "symbol": "unrelated"},
                {"anchor": "A1", "symbol": ".*"}, {"anchor": [], "symbol": "priceTotal"}, None,
            ],
        })
        self.assertEqual(len(calls), 1)
        self.assertFalse(trace["lookups"])

    def test_workflow_sees_local_script_and_exit_status_contract(self):
        trace, calls = inspect(
            ".github/workflows/release.yml",
            ["  run: bash tools/advance.sh", "  run: node -e \"console.log(pkg.tag)\""],
            {"tools/advance.sh": "next_tag=1\nwrite_tag \"$next_tag\"\n"},
            {"findings": []},
        )
        self.assertIn("tools/advance.sh:2", calls[0])
        self.assertIn("exit status", calls[0])
        self.assertFalse(trace["drafts"])

    def test_new_call_does_not_hide_distant_cleanup_behind_unrelated_anchors(self):
        lines = ["const filler = 1;"] * 40 + ["engine.start();"]
        flow = build_flow({"app.ts": "\n".join(lines), "engine.ts": "start() {\nsubscribe(topic)\n}\nstop() { unsubscribe() }"})
        flow._link(("app.ts", 41), ("engine.ts", 1))
        flow._link(("engine.ts", 1), ("engine.ts", 4))
        client = Mock()
        client.complete_json.return_value = {"findings": []}
        with patch("evoagent.review.behavior.snapshot", return_value=flow):
            review_contracts(added("app.ts", *lines), client, None, behavioral=True)
        text = client.complete_json.call_args.args[2]
        self.assertIn("engine.ts:4", text)
        self.assertIn("A41 ->", text)

    def test_boundary_probes_distinguish_missing_null_and_async_interleavings(self):
        _, calls = inspect("s.py", ['value = row.get("result", {}).get("amount")'], {},
                           {"findings": []}, {"decisions": []})
        self.assertIn("explicit None", calls[0])
        _, calls = inspect("view.ts", ["map.once('changed', () => attach(snapshot));"], {}, {"findings": []})
        self.assertIn("second event", calls[0])

    def test_runtime_is_read_from_a_real_declaration_not_guessed_from_syntax(self):
        _, calls = inspect("scripts/app.sh", ["node -e 'console.log(cfg?.mode)'"],
                           {"package.json": '{"engines":{"node":">=20.0"}}'}, {"findings": []})
        self.assertIn(">=20.0", calls[0])
