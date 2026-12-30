import os
import tempfile
import unittest
import json

from evoagent.agentic_core import BoundedRole
from evoagent.context_manager import ContextManager
from evoagent.memory import MemoryManager
from evoagent.runtime import (
    AgentRuntime, AgentTool, RuntimeNode, ToolProtocolError, ToolRegistry,
)
from evoagent.store import TaskStore, utc_now
from evoagent.telemetry import ExecutionLedger


class BoundedRoleProtocolTests(unittest.TestCase):
    def test_role_final_payload_without_action_is_normalized(self):
        class FinalPayloadClient:
            provider = "fake"
            model = "fake"

            def complete_json(_self, _role, _prompt, _user, ledger=None, max_tokens=None):
                return {"findings": []}

        role = BoundedRole(
            "security", "Return a finding payload.", FinalPayloadClient(), 1000, 10,
            context_manager=ContextManager(),
        )
        registry = ToolRegistry([])

        result = role.run(
            json.dumps({"phase": "worker"}), registry, ExecutionLedger("agentic")
        )

        self.assertEqual("final", result["action"])
        self.assertEqual([], result["findings"])

    def test_known_role_final_payloads_are_normalized(self):
        payloads = {
            "lead": {"delegations": []},
            "security": {"findings": []},
            "correctness-reliability": {"findings": []},
            "critic": {"decisions": []},
        }

        for role_name, payload in payloads.items():
            class FinalPayloadClient:
                provider = "fake"
                model = "fake"

                def complete_json(_self, _role, _prompt, _user, ledger=None, max_tokens=None):
                    return payload

            role = BoundedRole(
                role_name, "Return a final payload.", FinalPayloadClient(), 1000, 10,
                context_manager=ContextManager(),
            )

            result = role.run(
                json.dumps({"phase": "worker"}), ToolRegistry([]),
                ExecutionLedger("agentic"),
            )

            self.assertEqual("final", result["action"])


class RuntimeMemoryTests(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.store = TaskStore(self.path)

    def tearDown(self):
        os.unlink(self.path)

    def test_runtime_restores_completed_node_checkpoints(self):
        self.store.create("runtime-task", "org/repo", 1, {})
        runtime = AgentRuntime(max_steps=4, timeout_seconds=5)
        calls = []
        nodes = [
            RuntimeNode("plan", lambda _state: calls.append("plan") or {"value": 2}),
            RuntimeNode(
                "execute",
                lambda state: calls.append("execute") or {"result": state["value"] * 3},
            ),
        ]

        first = runtime.execute({}, nodes, "runtime-task", self.store)
        second = runtime.execute({}, nodes, "runtime-task", self.store)

        self.assertEqual(6, first["result"])
        self.assertEqual(6, second["result"])
        self.assertEqual(["plan", "execute"], calls)

    def test_tool_registry_validates_arguments_before_invocation(self):
        calls = []
        registry = ToolRegistry([AgentTool(
            "lookup", "Lookup one key.",
            {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"], "additionalProperties": False,
            },
            lambda key: calls.append(key) or "value:%s" % key,
        )])

        with self.assertRaisesRegex(ToolProtocolError, "unknown tool arguments"):
            registry.invoke("lookup", {"key": 7, "unexpected": True})

        self.assertEqual([], calls)
        self.assertEqual("value:x", registry.invoke("lookup", {"key": "x"}))
        self.assertEqual(["x"], calls)

    def test_memory_recall_is_repository_and_tenant_isolated(self):
        memory = MemoryManager(self.store, recall_limit=5)
        memory.remember(
            "tenant-a", "org/repo", "semantic", "review_feedback",
            "SEC-EVAL was a confirmed missed issue in authentication code",
            importance=0.9,
        )
        memory.remember(
            "tenant-b", "org/repo", "semantic", "review_feedback",
            "REL-DEBUG-PRINT was accepted", importance=0.9,
        )

        recalled = memory.recall(
            "tenant-a", "org/repo", "authentication SEC-EVAL security"
        )

        self.assertEqual(1, len(recalled))
        self.assertIn("SEC-EVAL", recalled[0]["content"])
        self.assertEqual([], memory.recall("tenant-a", "org/other", "SEC-EVAL"))

    def test_recall_without_expired_memories_does_not_start_a_write(self):
        statements = []
        with self.store.review_session():
            with self.store._connection() as conn:
                conn.set_trace_callback(statements.append)
            self.assertEqual([], MemoryManager(self.store).recall("tenant-a", "org/repo", "query"))
        self.assertTrue(any("SELECT" in sql.upper() for sql in statements))
        self.assertFalse(any(sql.upper().startswith(("BEGIN", "DELETE")) for sql in statements))

    def test_memory_recall_purges_expired_records(self):
        self.store.save_agent_memory({
            "id": "expired-memory", "tenant_id": "tenant-a",
            "repository": "org/repo", "task_id": "old-task", "agent": "agent",
            "scope": "working", "kind": "observation", "content": "expired content",
            "keywords": ["expired"], "metadata": {}, "importance": 0.5,
            "created_at": utc_now(), "expires_at": "2000-01-01T00:00:00+00:00",
        })

        MemoryManager(self.store).recall("tenant-a", "org/repo", "expired")

        self.assertEqual([], self.store.list_agent_memories(
            "tenant-a", "org/repo", ("working",), 10
        ))
        with self.store._connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM agent_memories WHERE id='expired-memory'").fetchone())

    def test_tool_observation_is_written_and_visible_to_next_agent_step(self):
        memory = MemoryManager(self.store, recall_limit=8)
        seen = []

        class ToolThenFinalClient:
            provider = "fake"
            model = "fake"

            def complete_json(_self, _role, _prompt, user, ledger=None, max_tokens=None):
                managed = json.loads(user)
                task = json.loads(managed["task"])
                seen.append(task.get("working_memory"))
                if ledger:
                    ledger.record_model("security", "fake", "fake", {
                        "prompt_tokens": 10, "completion_tokens": 3,
                    }, 1)
                if len(seen) == 1:
                    return {"action": "tool", "tool": "lookup", "arguments": {"key": "auth"}}
                return {"action": "final", "findings": []}

        def supplier():
            values = memory.recall_working("tenant-a", "org/repo", "task")
            return ContextManager.format_memories(values) if values else None

        def sink(agent, observation):
            memory.remember_observation(
                "tenant-a", "org/repo", "task", agent, observation,
            )

        role = BoundedRole(
            "security", "Use facts.", ToolThenFinalClient(), 1000, 10,
            context_manager=ContextManager(), working_memory_supplier=supplier,
            observation_sink=sink,
        )
        registry = ToolRegistry([AgentTool(
            "lookup", "Lookup a fact.", {
                "type": "object", "properties": {"key": {"type": "string"}},
                "required": ["key"], "additionalProperties": False,
            }, lambda key: {"evidence_id": "lookup:%s" % key, "output": {"value": "allowed"}},
        )])

        role.run(json.dumps({"phase": "worker"}), registry, ExecutionLedger("agentic"))

        self.assertIsNone(seen[0])
        self.assertEqual("tool_observation", seen[1]["items"][0]["kind"])
        self.assertIn("lookup:auth", seen[1]["items"][0]["content"])

    def test_task_consolidation_releases_working_memory_but_keeps_episode(self):
        memory = MemoryManager(self.store)
        memory.remember_observation("tenant-a", "org/repo", "task", "security", {
            "step": 1, "tool": "symbol", "ok": True,
            "result": {"evidence_id": "symbol:auth", "output": {"callers": ["api"]}},
        })

        memory.consolidate_task("tenant-a", "org/repo", "task", {"accepted_findings": []})

        self.assertEqual([], memory.recall_working("tenant-a", "org/repo", "task"))
        archived = memory.recall("tenant-a", "org/repo", "completed task")
        self.assertEqual("task_summary", archived[0]["kind"])

    def test_working_memory_is_isolated_by_agent_role(self):
        memory = MemoryManager(self.store)
        memory.remember_observation("tenant-a", "org/repo", "task", "security", {
            "step": 1, "tool": "lookup", "ok": True,
            "result": {"evidence_id": "security:auth", "output": "security fact"},
        })
        memory.remember_observation("tenant-a", "org/repo", "task", "correctness-reliability", {
            "step": 1, "tool": "lookup", "ok": True,
            "result": {"evidence_id": "correctness:auth", "output": "correctness fact"},
        })

        security = memory.recall_working(
            "tenant-a", "org/repo", "task", agent="security",
        )
        critic = memory.recall_working(
            "tenant-a", "org/repo", "task", agent="critic",
        )

        self.assertEqual(1, len(security))
        self.assertIn("security:auth", security[0]["content"])
        self.assertEqual([], critic)


if __name__ == "__main__":
    unittest.main()
