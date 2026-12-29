import unittest

from evoagent.review.lifecycle import observations


COPY = """class View {
    MemoryStream? buffer;
    async void Open() { await Load(file); }
    async void Start() { await Load(network); }
    async Task Load(Stream input) {
        try {
            await Clear();
            buffer = new MemoryStream();
            await input.CopyToAsync(buffer);
            buffer.Position = 0;
        } finally { Log(); }
    }
    async ValueTask Clear() {
        await gate.WaitAsync();
        await (buffer?.DisposeAsync() ?? ValueTask.CompletedTask);
        buffer = null;
        gate.Release();
    }
}"""

REMOVE = """class Library {
    var current: UUID?
    func discard() {
        if let key = current {
            erase(at: section, by: key)
            let groups = Store[.groups]
            if section < groups.count, let item = groups[section].rows.first {
                focus(item)
            }
        }
    }
    func erase(at index: Int, by token: UUID) {
        var groups = Store[.groups]
        groups[index].rows.removeAll { $0.uuid == token }
        Store[.groups] = groups
    }
    func focus(_ row: Row) { current = row.uuid }
}"""


class LifecycleTests(unittest.TestCase):
    def test_uninvoked_local_function_or_delegate_is_not_a_second_entry(self):
        for action in (
            "async Task Dormant() { await Load(network); }",
            "Func<Task> unused = async () => { await Load(network); };",
            "Func<Task> unused = async () => await Load(network);",
        ):
            with self.subTest(action=action):
                code = COPY.replace("await Load(network);", action)
                self.assertEqual(observations("View.cs", code.splitlines(), {9}), [])

    def test_guarded_removal_preserves_first_item(self):
        for guard in (
            "guard groups[index].rows.first?.uuid != token else { return }",
            "if groups[index].rows.first?.uuid == token { return }",
            "guard groups[index].rows.count >= 2 else { return }",
            "guard let head = groups[index].rows.first, head.uuid != token else { return }",
        ):
            with self.subTest(guard=guard):
                code = REMOVE.replace("groups[index].rows.removeAll", guard + "\n        groups[index].rows.removeAll")
                self.assertEqual(observations("Library.swift", code.splitlines(), {7}), [])

    def test_two_callers_can_interleave_even_if_cleanup_itself_takes_a_lock(self):
        for code in (COPY, COPY.replace("buffer", "_output").replace("Load", "Convert")
                     .replace("await (", "").replace("DisposeAsync() ?? ValueTask.CompletedTask)", "Dispose()")):
            rows = observations("View.cs", code.splitlines(), {9})
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual((row["kind"], row["line"]), ("overlap", 9))
            self.assertTrue({2, 3, 4, 7, 8, 10, 15} <= set(row["related"]))
            self.assertIn("CopyToAsync", row["fact"])

    def test_shared_field_and_two_unguarded_callers_are_required(self):
        for code in (
            COPY.replace("await Clear();", "await gate.WaitAsync(); await Clear();"),
            COPY.replace("await Clear();", "if (busy) return; await Clear();"),
            COPY.replace("await Load(file);", "if (busy) return; await Load(file);"),
            COPY.replace("await Load(file);", "// await Load(file);\n"),
            COPY.replace("await Load(file);", "await Load(network);").replace("Start()", "Open()"),
            COPY.replace("buffer = new", "var buffer = new"),
            COPY.replace("buffer?.Dispose", "other?.Dispose"),
            COPY.replace("MemoryStream? buffer;", "").replace("await Load(file);", "\nMemoryStream? buffer;\nawait Load(file);"),
            COPY.replace("await Clear();", "MemoryStream? buffer;\nawait Clear();"),
            COPY.replace("buffer.Position", "local.Position"),
        ):
            with self.subTest(code=code):
                self.assertEqual(observations("View.cs", code.splitlines(), set(range(1, 30))), [])

    def test_last_selected_item_traces_both_helpers_and_storage(self):
        for code in (REMOVE, REMOVE.replace("current", "chosenID").replace("erase", "drop"),
                     REMOVE.replace("var groups = Store[.groups]", "var groups = Store[.groups]\n"
                                    "        guard index > 0, index < groups.count else { return }")):
            rows = observations("Library.swift", code.splitlines(), {7})
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual((row["kind"], row["line"]), ("empty", 7))
            cited = [code.splitlines()[n - 1] for n in row["related"]]
            self.assertTrue({4, 5, 8} <= set(row["related"]))
            self.assertTrue(any("removeAll" in line for line in cited))
            self.assertTrue(any("row.uuid" in line for line in cited))
            self.assertIn(".first", row["fact"])

    def test_skip_fallback_guard_wrong_key_wrong_collection_and_unknown_helper(self):
        for code in (
            REMOVE.replace("focus(item)\n            }", "focus(item)\n            } else { current = nil }"),
            REMOVE.replace("var groups", "current = nil\n        var groups"),
            REMOVE.replace("var groups", "reset()\n        var groups")
            .replace("func focus", "func reset() { current = nil }\n    func focus"),
            REMOVE.replace("Store[.groups] = groups", "Store[.groups] = groups\n        current = nil"),
            REMOVE.replace("var groups", "guard rows.count > 1 else { return }\n        var groups"),
            REMOVE.replace("by: key", "by: other"),
            REMOVE.replace("rows.removeAll", "columns.removeAll"),
            REMOVE.replace("func focus", "func another"),
            REMOVE.replace("current = row.uuid", "preview = row.uuid"),
            REMOVE.replace("Store[.groups] = groups", "print(groups)"),
            REMOVE.replace("var current: UUID?", "var current: UUID? { didSet { update() } }"),
        ):
            with self.subTest(code=code):
                self.assertEqual(observations("Library.swift", code.splitlines(), set(range(1, 30))), [])

    def test_direct_selection_assignment_and_changed_removal_are_linked(self):
        source = """struct Choice {
            var selected: Int?
            var entries: [Item]
            mutating func choose() {
                if let value = selected {
                    drop(value)
                    if let next = entries.first { selected = next.code }
                }
            }
            mutating func drop(_ id: Int) { entries.removeAll { $0.code == id } }
        }"""
        rows = observations("Choice.swift", source.splitlines(), {10})
        self.assertEqual([(r["kind"], r["line"]) for r in rows], [("empty", 10)])
        self.assertIn(7, rows[0]["related"])

    def test_only_changed_evidence_can_anchor(self):
        self.assertEqual(observations("View.cs", COPY.splitlines(), {1}), [])
        self.assertEqual(observations("View.py", COPY.splitlines(), {9}), [])
        self.assertEqual(observations("Lib.swift", REMOVE.splitlines(), set()), [])
