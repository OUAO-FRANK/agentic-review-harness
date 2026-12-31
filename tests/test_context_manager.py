import json
import os
import tempfile
import unittest

from evoagent.agentic_core import AgenticReviewer
from evoagent.context_manager import ContextManager, estimate_tokens
from evoagent.diff_parser import parse_hunks, parse_unified_diff
from evoagent.memory import MemoryManager
from evoagent.store import TaskStore


def large_diff():
    values = []
    for index in range(12):
        path = "src/module_%02d.py" % index
        content = "value_%d = transform(input_%d)" % (index, index)
        if index == 9:
            path = "src/auth.py"
            content = "result = eval(user_token)"
        values.extend([
            "--- a/%s" % path,
            "+++ b/%s" % path,
            "@@ -1,2 +1,3 @@ function_%d" % index,
            " context = True",
            "+%s" % content,
            "+audit(value_%d)" % index,
            *["+trace_%d_%d = normalize(value_%d)" % (index, line, index) for line in range(18)],
        ])
    return "\n".join(values) + "\n"


class CapturingClient:
    provider = "fake"
    model = "fake-model"

    def __init__(self):
        self.tasks = []

    def complete_json(self, role, _system, user, ledger=None, max_tokens=None):
        managed = json.loads(user)
        task = json.loads(managed["task"])
        self.tasks.append((role, task, managed))
        if ledger:
            ledger.record_model(
                role, self.provider, self.model,
                {"prompt_tokens": 20, "completion_tokens": 5}, 1,
            )
        if role == "lead" and task["phase"] == "delegate":
            return {"action": "final", "delegations": [{
                "assignment_id": "security-1", "worker": "security",
                "objective": "Review authentication and dynamic execution.",
                "files": ["src/auth.py"], "risk_domains": ["authorization"],
            }], "risk_level": "high"}
        if role == "lead" and task["phase"] == "assess-workers":
            return {
                "action": "final", "revision_requests": [],
                "critic_objective": "Verify candidates.",
            }
        if role == "lead" and task["phase"] == "finalize":
            return {
                "action": "final", "accepted_finding_indices": [],
                "confidence_adjustments": [],
            }
        if role in {"security", "correctness-reliability"}:
            return {"action": "final", "findings": []}
        if role == "critic":
            return {"action": "final", "decisions": []}
        raise AssertionError((role, task))


class ContextManagerTests(unittest.TestCase):
    def test_sparse_excerpt_identifies_the_original_added_line(self):
        diff = (
            "--- a/t.py\n+++ b/t.py\n@@ -99,0 +100,302 @@\n"
            + "".join(f"+n{i} = {i}\n" for i in range(300))
            + "+value = retry()\n+done(value)\n"
        )
        manager = ContextManager()
        truncated = set()
        view = manager.compress_diff(diff, max_tokens=512, truncated_paths=truncated)
        rendered = manager.render_diff_view(view)
        self.assertIn("...\n+399 | n299 = 299\n+400 | value = retry()\n+401 | done(value)", rendered)
        self.assertNotIn("@@ -99,0 +100,302 @@", rendered)
        self.assertEqual({"t.py"}, truncated)
        self.assertEqual(1, view["compression"]["truncated_hunks"])
        self.assertLessEqual(estimate_tokens(view), 512)

    def test_excerpt_tracks_both_sides_across_gaps_and_no_newline_markers(self):
        diff = (
            "--- a/t.py\n+++ b/t.py\n@@ -8,104 +31,104 @@\n"
            " unchanged\n-retry(before)\n+retry(after)\n"
            + "".join(f" unchanged_{i} = {i}\n" for i in range(100))
            + " end\n-commit(old)\n\\ No newline at end of file\n+commit(new)\n"
            "\\ No newline at end of file\n"
        )
        manager = ContextManager()
        view = manager.compress_diff(diff, max_tokens=512)
        text = manager.render_diff_view(view)
        self.assertIn("=31 | unchanged\n-9 | retry(before)\n+32 | retry(after)", text)
        self.assertIn("...\n=133 | end\n-111 | commit(old)", text)
        self.assertIn("+134 | commit(new)", text)
        self.assertLessEqual(estimate_tokens(view), 512)

    def test_uncompressed_hunk_remains_verbatim(self):
        diff = "--- a/t.py\n+++ b/t.py\n@@ -9 +12 @@\n-foo()\n+bar()\n"
        truncated = set()
        view = ContextManager().compress_diff(diff, truncated_paths=truncated)
        self.assertEqual(parse_hunks(diff)[0].content, view["selected_hunks"][0]["content"])
        self.assertFalse(view["compression"]["applied"])
        self.assertFalse(truncated)

    def test_oversized_context_line_does_not_hide_the_following_change(self):
        diff = "--- a/t.py\n+++ b/t.py\n@@ -22 +22,2 @@\n " + "中" * 2000 + "\n+retry()\n"
        manager = ContextManager()
        view = manager.compress_diff(diff, max_tokens=512)
        self.assertIn("...\n+23 | retry()", manager.render_diff_view(view))
        self.assertLessEqual(estimate_tokens(view), 512)

    def test_fitting_to_a_small_budget_never_splits_a_numbered_row(self):
        diff = "--- a/t.py\n+++ b/t.py\n@@ -40,0 +41,500 @@\n" + "+retry()\n" * 500
        manager = ContextManager()
        for budget in (400, 512, 256):
            with self.subTest(budget=budget):
                truncated = set()
                view = manager.compress_diff(diff, max_tokens=budget, truncated_paths=truncated)
                self.assertLessEqual(estimate_tokens(view), budget)
                self.assertEqual({"t.py"}, truncated)
                self.assertTrue(view["compression"]["applied"])
                if budget >= 400:
                    rows = view["selected_hunks"][0]["content"].splitlines()
                    self.assertIn("+41 | retry()", rows)
                    self.assertEqual("...", rows[-1])
                    for number, row in enumerate(rows[1:-1], 41):
                        self.assertEqual(f"+{number} | retry()", row)

    def test_managed_task_clips_a_diff_only_between_lines(self):
        manager = ContextManager()
        diff = "--- a/t.py\n+++ b/t.py\n@@ -0,0 +1,500 @@\n" + "+retry()\n" * 500
        rendered = manager.render_diff_view(manager.compress_diff(diff, max_tokens=1800))
        task = json.dumps({"diff": rendered})
        compact = json.loads(manager._compact_task(task, 512))["diff"]
        self.assertLess(len(compact), len(rendered))
        self.assertTrue(compact.endswith("\n...<omitted>..."))
        self.assertTrue(rendered.startswith(compact.rsplit("\n", 1)[0] + "\n"))

    def test_token_estimate_preserves_ascii_unicode_and_serialized_costs(self):
        class IteratedText(str):
            def __iter__(self):
                return iter("中")

        cases = (
            ("", 0), ("abcd", 6), ("ab中😀", 7), ({"x": "中"}, 8), (IteratedText("abcd"), 8),
        )
        for value, tokens in cases:
            with self.subTest(value=value):
                self.assertEqual(estimate_tokens(value), tokens)

    def test_large_mixed_text_counts_ascii_in_bulk_and_preserves_unicode_costs(self):
        from unittest.mock import patch

        # Includes NUL, DEL, CJK, a non-BMP code point and a lone surrogate.
        text = ("a\x00\x7f中😀\ud800" * 4096)
        with patch("evoagent.context_manager.ord", create=True, side_effect=AssertionError("per character")):
            self.assertEqual(estimate_tokens(text), 16132)

    def test_large_diff_uses_risk_ranked_hunk_map_reduce(self):
        manager = ContextManager(
            context_window_tokens=4096, input_token_budget=2500,
            diff_token_budget=900, map_chunk_tokens=160,
        )

        compressed = manager.compress_diff(
            large_diff(), "task", "security", focus_files=["src/auth.py"],
            risk_domains=["authorization", "token"],
        )

        self.assertEqual("semantic-diff-v1", compressed["format"])
        self.assertTrue(compressed["compression"]["applied"])
        self.assertGreater(compressed["compression"]["map_chunks"], 1)
        self.assertIn(
            "src/auth.py", {item["path"] for item in compressed["selected_hunks"]}
        )
        self.assertLess(compressed["compressed_estimated_tokens"], compressed["original_estimated_tokens"])
        self.assertLessEqual(estimate_tokens(compressed), 1000)

    def test_old_observations_are_summarized_and_evidence_is_retained(self):
        manager = ContextManager(
            observation_token_budget=350, recent_observations=1,
        )
        observations = [
            {
                "step": index, "tool": "read_file", "ok": True,
                "result": {
                    "evidence_id": "read_file:%d" % index,
                    "tool": "read_file",
                    "output": {"path": "app.py", "content": "x" * 1600},
                },
            }
            for index in range(1, 5)
        ]

        compact, stats = manager.compact_observations(observations, 350)

        self.assertGreater(stats["summarized"], 0)
        rendered = json.dumps(compact)
        self.assertIn("read_file:4", rendered)
        self.assertLess(estimate_tokens(compact), 500)

    def test_managed_context_is_trimmed_before_model_call(self):
        manager = ContextManager(
            context_window_tokens=3000, input_token_budget=1200,
            observation_token_budget=300, recent_observations=1,
        )
        task = json.dumps({
            "phase": "review", "diff": "a" * 12000,
            "candidate_findings": [
                {"finding_index": index, "explanation": "b" * 1200}
                for index in range(8)
            ],
        })

        managed, stats = manager.build_managed_context(
            task, [], [], 4000, 60, system_prompt="review", max_output_tokens=512,
        )

        self.assertLessEqual(stats["estimated_input_tokens_after"], stats["input_token_limit"])
        compact_task = json.loads(managed["task"])
        self.assertEqual(8, len(compact_task["candidate_findings"]))
        self.assertEqual(7, compact_task["candidate_findings"][7]["finding_index"])


class ContextMemoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.store = TaskStore(self.path)

    def tearDown(self):
        os.unlink(self.path)

    def test_review_recall_and_semantic_diff_reach_agent_context(self):
        diff = large_diff()
        self.store.create("task", "org/repo", 1, {
            "mode": "agentic", "enabled_agents": ["lead", "security"],
        }, "tenant-a")
        memory = MemoryManager(self.store)
        memory.remember(
            "tenant-a", "org/repo", "semantic", "review_feedback",
            "Dynamic execution in auth token handling was a confirmed missed issue.",
            importance=0.95,
        )
        client = CapturingClient()
        manager = ContextManager(
            context_window_tokens=6000, input_token_budget=4000,
            diff_token_budget=1200,
        )
        reviewer = AgenticReviewer(
            self.store, client, memory_manager=memory, context_manager=manager,
        )

        reviewer.review_with_context(
            "task", diff, parse_unified_diff(diff), "org/repo", "tenant-a",
        )
        summary = reviewer.collaboration_summary("task")

        self.assertTrue(client.tasks)
        for _role, task, managed in client.tasks:
            self.assertIsInstance(task["diff"], str)
            self.assertIn("semantic-diff-v1", task["diff"])
            self.assertEqual("semantic-diff-v1", task["diff_context"]["format"])
            self.assertTrue(task["recalled_memory"]["items"])
            self.assertLessEqual(
                estimate_tokens(managed), managed["context_policy"]["input_token_limit"],
            )
        context = summary["context_management"]
        self.assertTrue(context["semantic_compression_enabled"])
        self.assertGreater(context["compression_calls"], 0)
        self.assertEqual(1, context["memory_recall"]["recalled"])
        self.assertIn("context_management", summary["execution"])


if __name__ == "__main__":
    unittest.main()
