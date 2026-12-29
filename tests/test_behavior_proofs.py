import textwrap
import unittest

from evoagent.models import ChangedLine
from evoagent.review import behavior_proofs
from evoagent.review.flow import FlowIndex
from evoagent.review.change_evidence import MECHANISMS


def inspect(path, code, *numbers):
    flow = FlowIndex()
    lines = textwrap.dedent(code).strip().splitlines()
    flow.lines[path] = lines
    anchors = {f"A{i}": ChangedLine(path, i, lines[i-1]) for i in numbers}
    rows = list(behavior_proofs.inspect_behavior(flow, anchors))
    for row in rows:
        if "scenario" in row:
            assert row["scenario"]["mechanism"] in MECHANISMS
    return rows


class BehaviorProofTests(unittest.TestCase):
    def test_blank_option_is_traced_to_the_overwrite_only_without_a_guard(self):
        code = """
            case "$item" in
              --label=*)
                value="${item#--label=}"
                value="${value#v}"
                printf '%s\\n' "$value" >"$file"
                exit 0
                ;;
            esac
        """
        rows = inspect("options.sh", code, 2, 5)
        self.assertEqual([r["kind"] for r in rows], ["empty_option"])
        self.assertIn("--label=", rows[0]["scenario"]["trigger"])
        self.assertIn(5, rows[0]["related"])
        sibling = code.replace("--label=*)", "--show) display ;;\n              --label=*)")
        self.assertEqual(inspect("options.sh", sibling, 3)[0]["kind"], "empty_option")
        self.assertFalse(inspect("options.sh", sibling.replace("--show)", "*)"), 3))
        for other in (code.replace("printf", '[[ -n "$value" ]] || exit 1\n    printf'),
                      code.replace('>"', '>>"'), code.replace("$value", "$other"),
                      code.replace("exit 0", "exit 1")):
            self.assertFalse(inspect("options.sh", other, 2, 5))

    def test_narrowing_finds_first_alias_across_widths(self):
        code = """
            fn read(id: u32) -> u32 {
                let slot = id as u16;
                if slot >= pool::len() {
                    return 0;
                }
                pool::get(slot)
            }
        """
        rows = inspect("pool.rs", code, 2)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertIn("65536", row["fact"])
        self.assertEqual(row["anchor"], "A2")
        self.assertIn(3, row["related"])
        self.assertEqual(set(row["scenario"]), {"title", "mechanism", "trigger", "effect", "test", "fix"})
        for other in (code.replace("u32", "u8"), code.replace("slot >=", "id >="),
                      code.replace("let slot", "if id > 20 { return 0; }\n                let slot"),
                      "/*\n" + code + "\n*/"):
            self.assertEqual(inspect("pool.rs", other, 2, 3), [])

    def test_serial_send_and_error_removal_are_distinct(self):
        code = """
            from fastapi import WebSocket
            async def fanout(clients: list[WebSocket], item):
                for client in clients:
                    try:
                        await client.send_json(item)
                    except Exception:
                        clients.remove(client)
        """
        rows = inspect("events.py", code, 5, 6, 7)
        self.assertEqual({r["kind"] for r in rows}, {"serial_send", "send_exception"})
        self.assertTrue(all("scenario" in r for r in rows))
        guarded = code.replace("except Exception:", "except ConnectionError:")
        self.assertEqual([r["kind"] for r in inspect("events.py", guarded, 5, 6)], ["serial_send"])
        concurrent = code.replace("await client.send_json(item)", "tasks.append(client.send_json(item))")
        self.assertEqual(inspect("events.py", concurrent, 5, 6), [])

    def test_invalid_json_and_disconnect_are_different_paths(self):
        code = """
            from fastapi import WebSocket, WebSocketDisconnect
            async def handle(peer: WebSocket):
                try:
                    while True:
                        msg = await peer.receive_json()
                except WebSocketDisconnect:
                    pass
                finally:
                    peers.remove(peer)
        """
        rows = inspect("route.py", code, 5)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertIn("JSONDecodeError", row["fact"])
        self.assertIn(6, row["related"])
        self.assertEqual(inspect("route.py", code.replace("except WebSocketDisconnect:", "except ValueError:"), 5), [])
        self.assertEqual(inspect("route.py", code.replace("peer.receive", "other.receive"), 5), [])

    def test_unopened_socket_and_unassigned_socket_are_distinct(self):
        code = """
            function create(address) {
              let socket;
              function start() {
                socket = new WebSocket(address);
              }
              start();
              return {
                send(message) {
                  if (socket.readyState === WebSocket.OPEN) {
                    socket.send(message);
                  }
                },
              };
            }
        """
        rows = inspect("stream.js", code, 9)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertIn("CONNECTING", row["fact"])
        self.assertIn("assigned", row["fact"])
        self.assertIn(6, row["related"])
        buffered = code.replace("}\n                },", "} else { queue(message); }\n                },")
        self.assertEqual(inspect("stream.js", buffered, 9), [])
        self.assertEqual(inspect("stream.js", code.replace("start();", "setTimeout(start);"), 9), [])

    def test_shell_branch_requirements_are_evidence_only(self):
        code = """
            if [[ "$done" == true ]]; then
                log done
            else
                if preview; then
                    echo preview
                elif approve; then
                    save "$target"
                else
                    echo skipped
                fi
            fi
        """
        rows = inspect("save.sh", code, 7)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertNotIn("scenario", row)
        self.assertIn("approve=true", row["fact"])
        self.assertIn("preview=false", row["fact"])
        self.assertIn(1, row["related"])
        self.assertEqual(inspect("save.sh", code.replace("fi", ""), 7), [])

    def test_mismatch_is_not_a_witness(self):
        flow = FlowIndex()
        flow.lines["a.rs"] = ["fn id(key: u16) {", "let k = key as u8;", "if k >= 5 { return; }", "}"]
        anchors = {"A1": ChangedLine("a.rs", 2, "other")}
        self.assertEqual(list(behavior_proofs.inspect_behavior(flow, anchors)), [])

    def test_literal_json_array_reaches_object_lookup_without_shape_check(self):
        code = """
            import json
            def load(file):
                try:
                    result = json.loads(file.read_text())
                except ValueError:
                    return {}
                if "invalid" in result:
                    return {}
                return result.get("count")
        """
        rows = inspect("data.py", code, 4)
        self.assertEqual(len(rows), 1)
        self.assertIn("[1]", rows[0]["fact"])
        self.assertIn(9, rows[0]["related"])
        guarded = code.replace('"invalid" in result', 'not isinstance(result, dict)')
        self.assertEqual(inspect("data.py", guarded, 4), [])
        self.assertEqual(inspect("data.py", code.replace("json.loads", "parser.loads"), 4), [])

    def test_shell_quoted_multiline_script_has_no_shell_branches(self):
        code = """
            if running; then
                data="$(tool '
                    if x then
                    else
                    end
                ')"
                write "$data"
            fi
        """
        rows = inspect("run.sh", code, 7)
        self.assertEqual(len(rows), 1)
        self.assertIn("running=true", rows[0]["fact"])

    def test_comment_is_not_a_rust_block(self):
        rows = inspect("app.rs", """
            // match all /* paths
            fn get(k: u32) {
                let k = k as u8;
                if k >= size() { return; }
            }
        """, 3)
        self.assertEqual(len(rows), 1)
        self.assertIn("256", rows[0]["fact"])

    def test_changed_flag_does_not_prove_synchronous_assignment(self):
        code = """
            function build(address) {
              let sock;
              let skip = false;
              skip = true;
              function init() {
                if (skip) return;
                sock = new WebSocket(address);
              }
              init();
              return {
                send(value) {
                  if (sock.readyState === WebSocket.OPEN) {
                    sock.send(value);
                  }
                }
              };
            }
        """
        self.assertEqual(inspect("events.js", code, 12), [])

    def test_rust_source_example_is_not_an_executed_cast(self):
        code = '''
            let example = r#"
            fn pick(id: u64) {
                let id = id as u8;
                if id >= max() { return; }
            }
            "#;
        '''
        self.assertEqual(inspect("demo.rs", code, 3), [])

    def test_rebound_parameter_is_not_known_to_be_a_websocket(self):
        code = """
            from fastapi import WebSocket, WebSocketDisconnect
            async def read(peer: WebSocket):
                peer = wrapper(peer)
                try:
                    data = await peer.receive_json()
                except WebSocketDisconnect:
                    pass
        """
        self.assertEqual(inspect("route.py", code, 5), [])

    def test_already_validated_payload_skips_serialization_claim(self):
        code = """
            import json
            from fastapi import WebSocket
            async def send(clients: list[WebSocket], data):
                json.dumps(data)
                for ws in clients:
                    try:
                        await ws.send_json(data)
                    except Exception:
                        clients.discard(ws)
        """
        self.assertEqual(inspect("ws.py", code, 8), [])

    def test_preceding_literal_ending_in_r_does_not_hide_real_code(self):
        rows = inspect("service.rs", """
            const LABEL: &str = "color";
            fn pick(id: u32) {
                let id = id as u8;
                if id >= count() { return; }
            }
        """, 3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scenario"]["mechanism"], "overflow")
