import json
import unittest
from unittest.mock import Mock

from evoagent.models import ChangedLine
from evoagent.review.behavior import verify
from evoagent.review.flow import build_flow


BRANCH = [
    "export function format(row: any) {",
    "  if (!row) return 'missing';",
    "  if (row.count) {",
    "    return JSON.stringify(row.count);",
    "  }",
    "  return JSON.stringify(row);",
    "}",
]
STORAGE = [
    "async function publish(url: string) {",
    "  const pkg = await readPackage(url)",
    "  const output = join(tmpdir(), 'cache', pkg.tag)",
    *([""] * 23),
    "  records.map(async record => {",
    "    const dest = resolve(output, record.path)",
    "    await writeFile(dest, record.text)",
    "  })",
    "}",
]


def vote(lines, number, **changes):
    return dict(dict(index=0, verdict="supported", introduced=True, reachable=True, violated=True,
                     source=f"A{number}", quote=lines[number-1].strip(), reason="Zero skips the inner return",
                     actual='{"count":0}', expected="0"), **changes)


def check(lines, first, *remaining, snapshot=None):
    path = "feature.ts"
    flow = build_flow({path: "\n".join(lines if snapshot is None else snapshot)})
    anchors = {f"A{i}": ChangedLine(path, i, s) for i, s in enumerate(lines, 1)}
    problem = "Two packages with the same tag overwrite each other" if lines == STORAGE else "Zero returns a wrapper"
    draft = dict(anchor="A3", path=path, line=3, evidence=lines[2], title=problem, explanation=problem,
                 test="Check " + problem, origin="model")
    client = Mock()
    client.complete_json.side_effect = [{"decisions": rows} for rows in (first, *remaining)]
    result, = verify(client, None, {"drafts": [draft]}, anchors, flow, {path: []}, [], "", {})
    return result, [json.loads(c.args[2]) for c in client.complete_json.call_args_list]


class RecheckTests(unittest.TestCase):
    def test_distinct_outcomes_replayed_on_actual_fallback(self):
        result, requests = check(BRANCH, [vote(BRANCH, 4, verdict="unproven")], [vote(BRANCH, 6)])
        self.assertEqual(result["verdict"], "supported")
        self.assertEqual(result["prior"]["verdict"], "unproven")
        self.assertEqual(result["challenge"]["line"], 6)
        self.assertEqual(len(requests), 2)
        proposal, = requests[1]["proposals"]
        self.assertIn({"count": 0}, proposal["counterexample"]["inputs"])
        self.assertTrue(any(case["count"] is False for case in proposal["counterexample"]["inputs"]))
        self.assertIn("A6", proposal["check_sources"])
        self.assertNotIn("A3", requests[1]["sources"])

    def test_self_citation_rechecked_against_distant_write_via_intermediate_path(self):
        details = dict(reason="The second package reuses the first destination", actual="overwritten", expected="isolated")
        result, requests = check(STORAGE, [vote(STORAGE, 3, **details)], [vote(STORAGE, 29, **details)])
        self.assertEqual(result["verdict"], "supported")
        self.assertEqual(result["prior"]["reason"], "Proposal cited itself")
        self.assertEqual(result["challenge"]["line"], 29)
        for request in requests:
            proposal, = request["proposals"]
            self.assertTrue({"A28", "A29"} <= set(proposal["check_sources"]))
            self.assertNotIn("A3", request["sources"])
            self.assertIn("pkg.tag", str(proposal["counterexample"]))

    def test_retry_never_votes_for_itself_or_weakens_the_gate(self):
        first = vote(BRANCH, 4, verdict="unproven")
        for change in (dict(source="A3", quote=BRANCH[2].strip()), dict(quote="return somethingElse"),
                       dict(verdict="unproven"), dict(violated=False), dict(expected='{"count":0}'),
                       dict(actual=""), dict(source="A1", quote=BRANCH[0].strip())):
            with self.subTest(change=change):
                result, requests = check(BRANCH, [first], [vote(BRANCH, 6, **change)])
                self.assertEqual(len(requests), 2)
                self.assertEqual(result["verdict"], "unproven")

    def test_no_extra_vote_without_an_unresolved_concrete_case(self):
        pending = vote(BRANCH, 4, verdict="unproven")
        for rows in ([], [pending, pending], [vote(BRANCH, 4)],
                     [vote(BRANCH, 4, verdict="contradicted", reachable=False)],
                     [dict(pending, actual="0")], [dict(pending, quote="incorrect")]):
            self.assertEqual(len(check(BRANCH, rows)[1]), 1)
        guarded = [*BRANCH]
        guarded[2] = "  if (row.count !== undefined) {"
        for lines in (guarded, STORAGE[:27] + ["    await writeFile(another, record.text)", "  })", "}"]):
            result, requests = check(lines, [vote(lines, 3)])
            self.assertEqual(result["verdict"], "unproven")
            self.assertEqual(len(requests), 1)
        self.assertEqual(len(check(BRANCH, [pending], snapshot=guarded)[1]), 1)

    def test_shadowed_names_and_out_of_scope_aliases_are_not_effects(self):
        for rows in (["records.map(async output => {", "await writeFile(output, record.text)", "})"],
                     ["if (enabled) {", "const dest = join(output, file)", "}", "await writeFile(dest, text)"],
                     ["records.map(async record => {", "const output = load(record)",
                      "const dest = join(output, file)", "await writeFile(dest, text)", "})"]):
            lines = STORAGE[:3] + rows + ["}"]
            with self.subTest(rows=rows):
                result, requests = check(lines, [vote(lines, 3)], [])
                self.assertEqual(len(requests), 1)
                self.assertEqual(result["verdict"], "unproven")

    def test_replay_preserves_nonzero_index_and_does_not_revote_settled_claims(self):
        path = "feature.ts"
        flow = build_flow({path: "\n".join(BRANCH)})
        anchors = {f"A{i}": ChangedLine(path, i, s) for i, s in enumerate(BRANCH, 1)}
        drafts = [dict(anchor=f"A{i}", path=path, line=i, evidence=BRANCH[i-1],
                       title="Check value", explanation="Zero", test="With zero") for i in (2, 3)]
        client = Mock()
        client.complete_json.side_effect = [
            {"decisions": [vote(BRANCH, 4), vote(BRANCH, 4, verdict="unproven", index=1)]},
            {"decisions": [vote(BRANCH, 6, index=1), vote(BRANCH, 6, index=0, verdict="unproven")]},
        ]
        votes = verify(client, None, {"drafts": drafts}, anchors, flow, {path: []}, [], "", {})
        self.assertEqual([v["verdict"] for v in votes], ["supported", "supported"])
        self.assertNotIn("prior", votes[0])
        self.assertEqual(votes[1]["prior"]["index"], 1)
        proposal, = json.loads(client.complete_json.call_args.args[2])["proposals"]
        self.assertEqual(proposal["index"], 1)
