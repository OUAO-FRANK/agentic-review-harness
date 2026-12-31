"""Offline reviews at the real worker, critic and release boundaries."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from evoagent.agentic_core import AgenticReviewer
from evoagent.diff_parser import parse_unified_diff
from evoagent.gates import FindingGate
from evoagent.harness import ReviewHarness
from evoagent.review.adjudication import worker_findings
from evoagent.review.policy import Policies
from evoagent.review.workspace import Workspace
from evoagent.store import TaskStore
from test_behavior import example
from test_direct_review import CHANGE
from test_review_integrity import CLAIM, DIFF


class Jury:
    provider = model = "fixture"

    def __init__(self, findings=(), votes=(), selection=()):
        self.findings, self.votes, self.selection = findings, votes, selection
        self.inputs = {}

    def complete_json(self, role, system, user, ledger, max_tokens):
        task = json.loads(json.loads(user)["task"])
        self.inputs[role] = task
        ledger.record_model(role, self.provider, self.model, {"prompt_tokens": 40, "completion_tokens": 1}, 1)
        if role == "lead":
            return dict(action="final", delegations=[], revision_requests=[],
                        accepted_finding_indices=list(self.selection), risk_level="normal")
        if role == "critic":
            return dict(action="final", decisions=list(self.votes))
        return dict(action="final", findings=list(self.findings))


class CandidatePolicyTests(unittest.TestCase):
    def review(self, client, diff=DIFF):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        store = TaskStore(str(Path(tmp) / "review.db"))
        self.addCleanup(store.close)
        options = dict(mode="agentic", base_sha="a"*40, head_sha="b"*40,
                       enabled_agents=["lead", "security", "critic"])
        store.create("id", "team/app", 1, options)
        policy = Policies({}).resolve("default", "team/app")
        workspace = Workspace.prepare(policy, diff, options)
        return ReviewHarness(store, AgenticReviewer(store, client)).run(
            "id", "team/app", 1, diff, workspace=workspace)

    def test_independent_scanner_evidence_survives_missing_or_negative_votes(self):
        negative = dict(finding_index=0, accepted=False, objections=["looks safe"], confidence_adjustment=-1)
        for votes in ([], [negative], [negative, dict(negative, accepted=True)]):
            with self.subTest(votes=votes):
                report = self.review(Jury(votes=votes), DIFF.replace("x = 2", "x = eval(payload)"))
                self.assertEqual(["SEC-EVAL"], [f.rule_id for f in report.findings])
                self.assertEqual([], report.execution["candidates"])
                decision, = report.collaboration["resolution"]
                self.assertEqual("independent-scanner", decision["reason"])

    def test_supplemental_scanner_needs_the_matching_call_and_argument(self):
        from evoagent.gates import scanner_matches
        from evoagent.review_rules import ContextRuleReviewer

        for text, matched in [
            ("open(base / user_path)", True),
            ("open(config)  # open(base / user_path)", False),
            ("yaml.load(data)", True),
            ("yaml.load(data, Loader=yaml.SafeLoader)", False),
            ("other('yaml.load(data)')", False),
        ]:
            with self.subTest(text=text):
                diff = DIFF.replace("x = 2", text)
                parsed = parse_unified_diff(diff)
                candidate, = ContextRuleReviewer().review(diff, parsed)
                self.assertEqual(matched, bool(scanner_matches([candidate], parsed, diff, {})))

    def test_rule_lookalikes_do_not_become_independent_evidence(self):
        for text in ('note = "eval(payload)"', 'x = 2  # eval(payload)', 'other("eval(payload)")'):
            with self.subTest(text=text):
                report = self.review(Jury(selection=[0]), DIFF.replace("x = 2", text))
                self.assertFalse(report.findings)
                self.assertEqual([], report.execution["candidates"])

    def test_python_literals_do_not_hide_a_real_call_on_the_same_line(self):
        from evoagent.reviewer import LocalRuleReviewer, SecurityRuleReviewer

        cases = [
            ('"app/code.py": "value = eval(payload)",', False),
            ('text = r"exec(text)"  # eval(x)', False),
            ('text = "eval(x)" + "exec(x)"', False),
            ('label = "使用 eval(x)" + str(eval(payload))', True),
            ('value = eval("eval(x)")', True),
            ('value = f"{eval(payload)}"', True),
            ('value = eval(', True),
        ]
        for text, expected in cases:
            diff = DIFF.replace("x = 2", text)
            for scanner in (LocalRuleReviewer(), SecurityRuleReviewer()):
                with self.subTest(text=text, scanner=scanner.name):
                    hits = scanner.review(diff, parse_unified_diff(diff))
                    self.assertEqual(["SEC-EVAL"] if expected else [], [hit.rule_id for hit in hits])

    def test_quoted_patterns_and_other_languages_keep_their_own_semantics(self):
        from evoagent.reviewer import LocalRuleReviewer, ReliabilityRuleReviewer

        for text, rule in [
            ("# run(command, shell=True)", None),
            ("note = 'print(value)'", None),
            ('note = "db.execute(f\'SELECT {name}\')"', None),
            ("run(command, shell=True)", "SEC-SUBPROCESS-SHELL"),
            ("db.execute(f'SELECT {name}')", "SEC-SQL-CONCAT"),
            ('print("done")', "REL-DEBUG-PRINT"),
        ]:
            with self.subTest(text=text):
                diff = DIFF.replace("x = 2", text)
                parsed = parse_unified_diff(diff)
                hits = LocalRuleReviewer().review(diff, parsed)
                self.assertEqual([rule] if rule else [], [f.rule_id for f in hits])
                self.assertEqual(rule == "REL-DEBUG-PRINT", bool(ReliabilityRuleReviewer().review(diff, parsed)))
        js = DIFF.replace("a.py", "a.js").replace("x = 2", "const result = eval(data)")
        hit, = LocalRuleReviewer().review(js, parse_unified_diff(js))
        self.assertEqual("SEC-EVAL", hit.rule_id)

    def test_critic_disagreement_or_conflicting_votes_cannot_auto_publish_a_weak_claim(self):
        vote = dict(finding_index=0, accepted=False, objections=["no proof"])
        for votes in ([vote], [vote, dict(vote, accepted=True)], [dict(vote, accepted="true")]):
            with self.subTest(votes=votes):
                report = self.review(Jury([dict(CLAIM, severity="medium")], votes, [0]))
                self.assertFalse(report.findings)
                candidate, = report.execution["candidates"]
                self.assertEqual("needs-review", candidate["status"])
                self.assertEqual("contested", candidate["reason"])

    def test_unrelated_and_unavailable_tool_results_do_not_prove_a_high_risk_claim(self):
        parsed = parse_unified_diff(DIFF)
        for tool, output in [
            ("ast_analyze", {"path": "b.py", "valid": True, "dangerous_calls": [{"line": 1}]}),
            ("symbol", {"callers": [{"path": "a.py", "line": 2}]}),
            ("run_scanners", {"available": False, "runs": []}),
            ("git_context", {"path": "a.py", "line": 1}),
        ]:
            with self.subTest(tool=tool):
                result = {"evidence_id": "ref", "tool": tool, "output": output}
                candidate = worker_findings({
                    "findings": [dict(CLAIM, evidence_ids=["ref"])],
                    "_observations": [{"tool": tool, "result": result, "ok": True}],
                }, parsed, "security")
                self.assertFalse(FindingGate().apply(candidate, parsed).accepted)

    def test_worker_and_critic_get_scoped_independent_facts_even_on_empty_first_pass(self):
        client = Jury()
        snap = example(new="def first(items):\n    # now assume nonempty\n    return items[0]\n")
        with patch("evoagent.review.workspace.capture", return_value=snap):
            report = self.review(client, CHANGE)
        self.assertEqual(["BEHAVIOR-REGRESSION"], [f.rule_id for f in report.findings])
        for role in ("security", "critic"):
            fact, = client.inputs[role]["source_evidence"]
            self.assertEqual(("app/main.py", 2), (fact["caller"]["path"], fact["caller"]["line"]))
            self.assertEqual("new-exception", fact["reason"])
            self.assertNotIn("args", fact)
            self.assertNotIn("result = pick", json.dumps(fact))

    def test_agreement_cannot_overrule_the_same_callers_unreachable_branch(self):
        caller = "from .items import first\nrows = []\nif rows:\n    first(rows)\n"
        snapshot = example(caller, new="def first(items):\n    # now assume nonempty\n    return items[0]\n")
        claim = dict(CLAIM, path="app/items.py", line=2, severity="medium", evidence="# now assume nonempty",
                     call_chain=[dict(path="app/main.py", line=4, symbol="first")])
        vote = dict(finding_index=0, accepted=True)
        with patch("evoagent.review.workspace.capture", return_value=snapshot):
            report = self.review(Jury([claim], [vote], [0]), CHANGE)
        self.assertFalse(report.findings)
        self.assertEqual("blocked-caller", report.execution["candidates"][0]["reason"])
        self.assertIn("caller-branch-not-taken", str(report.execution["behavior"]))

    def test_unrelated_keyword_cannot_promote_an_injection_warning(self):
        report = self.review(Jury(), DIFF.replace("x = 2", "panel = render(shell=True)"))
        self.assertFalse(report.findings)

    def test_empty_revision_keeps_first_pass_candidates_and_coverage(self):
        class Revision(Jury):
            def complete_json(self, role, system, user, ledger, max_tokens):
                reply = super().complete_json(role, system, user, ledger, max_tokens)
                task = self.inputs[role]
                if role == "lead" and task["phase"] == "delegate":
                    reply["risk_level"] = "high"
                if role == "lead" and task["phase"] == "assess-workers":
                    original = task["assignments"][0]
                    reply["revision_requests"] = [dict(assignment_id=original["assignment_id"],
                                                      guidance="check the original caller")]
                if role == "security" and task.get("lead_feedback"):
                    reply["findings"] = []
                return reply

        worker = Revision([dict(CLAIM, severity="medium")], [dict(finding_index=0, accepted=True)], [0])
        report = self.review(worker)
        self.assertEqual(["CHECK"], [finding.rule_id for finding in report.findings])
        self.assertEqual("CHECK", worker.inputs["security"]["prior_findings"][0]["rule_id"])
        self.assertEqual(0, report.collaboration["worker_results"][0]["revision_round"])
        self.assertEqual([], report.collaboration["revision_results"][0]["findings"])

    def test_confidence_vote_does_not_turn_a_guess_into_a_finding(self):
        vote = dict(finding_index=0, accepted=True, confidence_adjustment=0.8)
        report = self.review(Jury([dict(CLAIM, severity="medium", confidence=0.2)], [vote], [0]))
        self.assertFalse(report.findings)
        self.assertEqual("needs-review", report.execution["candidates"][0]["status"])
