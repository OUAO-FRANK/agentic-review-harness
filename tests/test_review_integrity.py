"""Regression tests using the real grouped workflow and a metered offline worker."""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from evoagent.agentic_core import AgenticReviewer
from evoagent.context_manager import ContextManager
from evoagent.harness import ReviewHarness
from evoagent.memory import MemoryManager
from evoagent.review.policy import Policies
from evoagent.review.workspace import Workspace
from evoagent.store import TaskStore

DIFF = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
CLAIM = {"path": "a.py", "line": 1, "severity": "critical", "rule_id": "CHECK", "title": "Unexpected value",
         "evidence": "x = 2", "explanation": "Unexpected value", "fix": "Check x", "test": "Test x"}


class Worker:
    provider = model = "fixture"

    def __init__(self, response=None, concurrent=0):
        self.response = response if response is not None else {"findings": []}
        self.barrier = threading.Barrier(concurrent, timeout=5) if concurrent else None
        self.inputs = []

    def complete_json(self, role, system, user, ledger, max_tokens):
        context = json.loads(user)
        task = json.loads(context["task"])
        if role == "security":
            self.inputs.append(task["diff"])
        first_step = self.barrier and role == "security" and not context["observations"]
        if first_step:
            self.barrier.wait()
        ledger.record_model(role, self.provider, self.model,
                            {"prompt_tokens": 4200 if first_step else 50, "completion_tokens": 100}, 1)
        if first_step:
            self.barrier.wait()
            return {"action": "tool", "tool": "changed_line",
                    "arguments": {"path": task["changed_files"][0], "line": 1}}
        if role == "lead":
            return {"action": "final", "delegations": [], "revision_requests": [],
                    "risk_level": "high" if self.barrier else "normal", "accepted_finding_indices": [0]}
        return {"action": "final", **self.response}


class ReviewIntegrityTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = TaskStore(str(Path(directory) / "reviews.sqlite"))
        self.addCleanup(self.store.close)

    def review(self, worker, diff=DIFF, *, task="review", concurrency=2, budget=8000,
               retries=0, max_calls=32, **kwargs):
        options = {"mode": "agentic", "base_sha": "a" * 40, "head_sha": "b" * 40,
                   "enabled_agents": ["lead", "security"]}
        self.store.create(task, "org/repo", 1, options)
        policy = Policies({"defaults": {"max_calls": max_calls}}).resolve("default", "org/repo")
        workspace = Workspace.prepare(policy, diff, options)
        reviewer = AgenticReviewer(self.store, worker, default_token_budget=budget,
                                   max_concurrent_groups=concurrency, **kwargs)
        return ReviewHarness(self.store, reviewer, node_retries=retries).run(
            task, "org/repo", 1, diff, workspace=workspace,
        )

    def test_parallel_roles_charge_only_their_own_steps(self):
        diff = DIFF.replace("a.py", "one/a.py") + DIFF.replace("a.py", "two/a.py")
        for limit in (1, 2):
            with self.subTest(concurrent=limit):
                report = self.review(Worker(concurrent=limit), diff, task=str(limit), concurrency=limit)
                self.assertEqual("complete", report.execution["coverage"]["status"])
                self.assertEqual(7, report.execution["usage"]["calls"])
                self.assertEqual(9350, report.execution["total_tokens"])
        exhausted = self.review(Worker(concurrent=1), budget=4000)
        self.assertIn("security budget exhausted", exhausted.execution["coverage"]["reasons"])
        self.assertEqual(2, exhausted.execution["usage"]["calls"])

    def test_missing_or_invalid_findings_cannot_checkpoint_as_an_empty_review(self):
        for index, value in enumerate(({}, {"findings": None}, {"findings": {}}, {"findings": ["bad"]})):
            with self.subTest(response=value), self.assertRaisesRegex(RuntimeError, "incomplete group"):
                self.review(Worker(value), task=str(index))
        self.assertEqual("complete", self.review(Worker()).execution["coverage"]["status"])

    def test_unlocatable_claim_cannot_turn_into_a_clean_review(self):
        report = self.review(Worker({"findings": [dict(CLAIM, line=99)]}))
        self.assertEqual([], report.findings)
        self.assertEqual("partial", report.execution["coverage"]["status"])

    def test_partial_lead_assignment_does_not_hide_paths_in_a_packed_group(self):
        class NarrowPlan(Worker):
            def complete_json(self, role, system, user, ledger, max_tokens):
                result = super().complete_json(role, system, user, ledger, max_tokens)
                if role == "lead":
                    result["delegations"] = [{"worker": "security", "files": ["one/a.py"]}]
                return result

        diff = DIFF.replace("a.py", "one/a.py") + DIFF.replace("a.py", "two/a.py")
        result = self.review(NarrowPlan(), diff, max_calls=3)
        assignment, = result.collaboration["assignments"]
        self.assertEqual(assignment["files"], ["one/a.py", "two/a.py"])
        saved = self.store.load_checkpoints("review")["agentic-lead-session"]["state"]
        self.assertEqual(saved["session"]["target_groups"], 1)

    def test_invalid_group_retries_only_itself_and_all_attempts_count(self):
        class FlakyWorker(Worker):
            first = True

            def complete_json(self, role, system, user, ledger, max_tokens):
                result = super().complete_json(role, system, user, ledger, max_tokens)
                if role == "security" and "one/a.py" in user and self.first:
                    self.first = False
                    return {"action": "final"}
                return result

        diff = DIFF.replace("a.py", "one/a.py") + DIFF.replace("a.py", "two/a.py")
        client = FlakyWorker()
        result = self.review(client, diff, retries=1, max_calls=5)
        self.assertEqual("complete", result.execution["coverage"]["status"])
        self.assertEqual(5, result.execution["usage"]["calls"])
        self.assertEqual(2, sum("one/a.py" in text for text in client.inputs))
        self.assertEqual(1, sum("two/a.py" in text for text in client.inputs))
        limited = self.review(FlakyWorker(), diff, retries=1, max_calls=4, task="limited")
        self.assertIn("call-budget", limited.execution["coverage"]["reasons"])
        self.assertEqual(4, limited.execution["usage"]["calls"])

    def test_complete_hunk_sent_when_it_fits_and_clipping_reports_affected_file(self):
        large = "--- /dev/null\n+++ b/data/b.py\n@@ -0,0 +1,300 @@\n" + "".join(
            f"+val_{i} = {i} * 1000\n" for i in range(300)
        )
        client = Worker()
        full = self.review(client, large)
        self.assertIn("val_299", client.inputs[0])
        self.assertEqual("complete", full.execution["coverage"]["status"])
        clipped = self.review(Worker(), DIFF + large, task="clipped",
                              context_manager=ContextManager(diff_token_budget=900))
        self.assertEqual(["a.py"], clipped.files_reviewed)
        self.assertEqual("partial", clipped.execution["coverage"]["status"])
        self.assertIn("worker-diff-truncated", clipped.execution["coverage"]["reasons"])

    def test_second_stage_prompt_clipping_cannot_claim_complete_coverage(self):
        diff = DIFF.replace("x = 2", "x = " + "2" * 3000)
        manager = ContextManager(input_token_budget=1500)
        self.assertFalse(manager.compress_diff(diff)["compression"]["applied"])
        result = self.review(Worker(), diff, context_manager=manager)
        self.assertEqual("partial", result.execution["coverage"]["status"])

    def test_unverified_chain_or_weak_quote_remains_for_manual_review(self):
        for index, claim in enumerate((
            dict(CLAIM, call_chain=[{}]),
            dict(CLAIM, call_chain=[{"path": "a.py", "line": 1, "symbol": "absent"}]),
            dict(CLAIM, severity="medium", evidence="="),
        )):
            with self.subTest(claim=claim):
                result = self.review(Worker({"findings": [claim]}), task=str(index))
                self.assertEqual([], result.findings)
                self.assertEqual("needs-review", result.execution["candidates"][0]["status"])

    def test_consecutive_multiline_and_anchored_call_evidence_are_preserved(self):
        diff = DIFF.replace("+1 @@", "+1,2 @@").replace("x = 2", "x = price(item)\n+total += x")
        site = {"path": "a.py", "line": 1, "symbol": "price"}
        for index, quote in enumerate(("price(item)", "x = price(item)\ntotal += x")):
            with self.subTest(quote=quote):
                claim = dict(CLAIM, evidence=quote, call_chain=[site])
                report = self.review(Worker({"findings": [claim]}), diff, task=str(index))
                self.assertEqual(["CHECK"], [f.rule_id for f in report.findings])
        wrong = dict(CLAIM, evidence="x = price(item)\ntotal -= x", call_chain=[site])
        self.assertFalse(self.review(Worker({"findings": [wrong]}), diff).findings)

    def test_python_lookalikes_cannot_confirm_a_high_risk_call(self):
        for index, source in enumerate((
            "# x = price(item)", 'help = "x = price(item)"', "def price(item): pass",
            "class price(item): pass", "x = other(item)  # price(item)", "price(item",
        )):
            with self.subTest(source=source):
                site = {"path": "a.py", "line": 1, "symbol": "price"}
                claim = dict(CLAIM, evidence=source, call_chain=[site])
                result = self.review(Worker({"findings": [claim]}), DIFF.replace("x = 2", source), task=str(index))
                self.assertFalse(result.findings)
                self.assertEqual("needs-review", result.execution["candidates"][0]["status"])

    def test_python_call_checks_include_unchanged_hunk_context(self):
        diff = '--- a/a.py\n+++ b/a.py\n@@ -9,3 +9,3 @@\n text = """\n-old\n+price(item)\n """\n'
        site = {"path": "a.py", "line": 10, "symbol": "price"}
        claim = dict(CLAIM, line=10, evidence="price(item)", call_chain=[site])
        report = self.review(Worker({"findings": [claim]}), diff)
        self.assertFalse(report.findings)
        self.assertEqual("needs-review", report.execution["candidates"][0]["status"])

    def test_python_chain_verifies_each_site_and_preserves_real_calls(self):
        diff = ("--- a/a.py\n+++ b/a.py\n@@ -9 +9,4 @@\n-old\n"
                "+    x = store.price(\n+        item)\n+    save(x)\n+    # save(x)\n")
        first = {"path": "a.py", "line": 9, "symbol": "store.price"}
        second = {"path": "a.py", "line": 11, "symbol": "save"}
        for i, (start, end, accepted) in enumerate((
            (first, second, True),
            (dict(first, symbol="price"), second, True),
            (dict(first, symbol="other.price"), second, False),
            (first, dict(second, line=12), False),
            (first, dict(second, line=10), False),
        )):
            with self.subTest(start=start, end=end):
                claim = dict(CLAIM, line=9, evidence="x = store.price(", call_chain=[start, end])
                result = self.review(Worker({"findings": [claim]}), diff, task=str(i))
                self.assertEqual(accepted, bool(result.findings))

    def test_head_source_decides_when_hunk_hides_string_delimiters(self):
        from evoagent.diff_parser import parse_unified_diff
        from evoagent.gates import FindingGate
        from evoagent.review.adjudication import worker_findings

        diff = DIFF.replace("-1 +1", "-2 +2").replace("x = 2", "price(item)")
        parsed = parse_unified_diff(diff)
        site = {"path": "a.py", "line": 2, "symbol": "price"}
        claim = dict(CLAIM, line=2, evidence="price(item)", call_chain=[site])
        findings = worker_findings({"findings": [claim]}, parsed, "security")
        gate = FindingGate()
        self.assertTrue(gate.apply(findings, parsed).accepted)
        for text, accepted in (('help = """\nprice(item)\n"""', False), ("# cost\nprice(item)", True),
                               ("# cost\nprice(other)", False), ("bad syntax\nprice(item)", False)):
            with self.subTest(text=text):
                result = gate.apply(findings, parsed, diff=diff, sources={"a.py": text})
                self.assertEqual(accepted, bool(result.accepted))

    def test_unrelated_cross_file_call_cannot_complete_a_python_chain(self):
        site = {"path": "a.py", "line": 1, "symbol": "price"}
        caller = {"path": "b.py", "line": 1, "symbol": "checkout"}
        claim = dict(CLAIM, evidence="price(item)", call_chain=[site, caller])
        diff = DIFF.replace("x = 2", "price(item)") + DIFF.replace("a.py", "b.py")
        for index, (other, accepted) in enumerate((("checkout(item)", True), ('label = "checkout(item)"', False))):
            with self.subTest(other=other):
                report = self.review(Worker({"findings": [claim]}), diff.replace("x = 2", other), task=str(index))
                self.assertEqual(accepted, bool(report.findings))

    def test_same_name_elsewhere_on_the_line_cannot_confirm_a_quoted_example(self):
        site = {"path": "a.py", "line": 1, "symbol": "price"}
        claim = dict(CLAIM, evidence="price(item)", call_chain=[site])
        for index, (source, accepted) in enumerate((
            ("x = price(safe)  # price(item)", False),
            ('s = "price(item)"; x = price(safe)', False),
            ('x = price("price(item)")', False),
            ('s = "price(item)"; x = price(item)', True),
            ('总额 = store.price(item)', True),
        )):
            with self.subTest(source=source):
                result = self.review(Worker({"findings": [claim]}), DIFF.replace("x = 2", source), task=str(index))
                self.assertEqual(accepted, bool(result.findings))

    def test_scanner_ast_still_confirms_a_long_line_with_a_bounded_quote(self):
        diff = DIFF.replace("x = 2", "x = eval(user_input)  # " + "long comment " * 25)
        report = self.review(Worker(), diff)
        finding, = report.findings
        self.assertEqual("SEC-EVAL", finding.rule_id)
        self.assertEqual(1, finding.gate["strong_evidence_count"])

    def test_falsifier_and_gate_share_one_decision_with_memory(self):
        memory = MemoryManager(self.store)
        claim = dict(CLAIM, severity="medium", evidence="x = -1",
                     call_chain=[{"path": "a.py", "line": 1, "symbol": "x"}])
        result = self.review(Worker({"findings": [claim]}), memory_manager=memory)
        self.assertEqual([], result.findings)
        self.assertEqual(0, result.execution["gates"]["accepted"])
        self.assertEqual(1, result.execution["gates"]["rejected"])
        self.assertEqual(1, len(result.execution["rejected_findings"]))
        episodes = memory.recall("default", "org/repo", "CHECK")
        self.assertIn("finding_rejected", {item["kind"] for item in episodes})
        self.assertNotIn("finding_approved", {item["kind"] for item in episodes})
