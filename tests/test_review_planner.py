import unittest
from dataclasses import FrozenInstanceError

from evoagent.review.planner import ChangePlanner
from evoagent.review.types import ChangedFile, ChangeSet, ReviewGroup

BASE = "a" * 40
HEAD = "b" * 40
DIFF = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 existing
+new_line = 1
diff --git a/vendor/tool.py b/vendor/tool.py
--- a/vendor/tool.py
+++ b/vendor/tool.py
@@ -0,0 +1 @@
+ignored = True
diff --git a/src/package-lock.json b/src/package-lock.json
--- a/src/package-lock.json
+++ b/src/package-lock.json
@@ -0,0 +1 @@
+{}
diff --git a/src/generated.py b/src/generated.py
--- a/src/generated.py
+++ b/src/generated.py
@@ -0,0 +1 @@
+built = True
diff --git a/assets/logo.png b/assets/logo.png
--- a/assets/logo.png
+++ b/assets/logo.png
@@ -0,0 +1 @@
+binary
diff --git a/tests/test_app.py b/tests/test_app.py
--- a/tests/test_app.py
+++ b/tests/test_app.py
@@ -0,0 +1 @@
+assert True
"""


def change_for(paths, added_lines=1):
    diff = ""
    for path in paths:
        diff += f"--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{added_lines} @@\n"
        diff += "+value\n" * added_lines
    return ChangeSet.from_diff(diff, BASE, HEAD)


class ReviewPlannerTests(unittest.TestCase):
    def test_change_set_is_immutable_and_records_added_lines(self):
        change = ChangeSet.from_diff(DIFF, BASE, HEAD)
        self.assertEqual(BASE, change.base_sha)
        self.assertEqual(HEAD, change.head_sha)
        self.assertEqual(6, len(change.files))
        self.assertEqual((2,), change.file("src/app.py").added_lines)
        with self.assertRaises(FrozenInstanceError):
            change.head_sha = BASE

    def test_change_set_includes_deleted_file_without_added_lines(self):
        diff = "diff --git a/src/old.py b/src/old.py\n--- a/src/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old = 1\n"
        change = ChangeSet.from_diff(diff, BASE, HEAD)
        self.assertEqual((), change.file("src/old.py").added_lines)

    def test_change_set_rejects_invalid_shas_and_duplicate_paths(self):
        with self.assertRaises(ValueError):
            ChangeSet.from_diff(DIFF, "invalid", HEAD)
        with self.assertRaises(ValueError):
            ChangeSet.from_diff(DIFF + DIFF, BASE, HEAD)

    def test_filter_excludes_nonreviewable_paths_by_component(self):
        paths = tuple(item.path for item in ChangePlanner().reviewable_files(
            ChangeSet.from_diff(DIFF, BASE, HEAD)
        ))
        self.assertEqual(("src/app.py", "tests/test_app.py"), paths)
        self.assertTrue(ChangePlanner().is_reviewable("src/vendor_api.py"))
        self.assertTrue(ChangePlanner().is_reviewable("src/generated_client.py"))

    def test_review_group_identity_is_stable_and_validated(self):
        change = ChangeSet.from_diff(DIFF, BASE, HEAD)
        first = ReviewGroup.from_paths(change, ["tests/test_app.py", "src/app.py"], "module")
        second = ReviewGroup.from_paths(change, ["src/app.py", "tests/test_app.py"], "module")
        self.assertEqual(first.group_id, second.group_id)
        self.assertEqual(("src/app.py", "tests/test_app.py"), first.paths)
        self.assertEqual(HEAD, first.head_sha)
        with self.assertRaises(ValueError):
            ReviewGroup.from_paths(change, ["src/unknown.py"], "module")
        with self.assertRaises(ValueError):
            ReviewGroup.from_paths(change, ["src/app.py", "src/app.py"], "module")

    def test_planner_pairs_source_with_test_and_covers_files_once(self):
        paths = ["tests/test_parser.py", "src/parser.py", "src/cache.py", "vendor/skip.py"]
        first = ChangePlanner(max_files=2, max_tokens=256).plan(change_for(paths))
        second = ChangePlanner(max_files=2, max_tokens=256).plan(change_for(reversed(paths)))
        self.assertEqual([group.group_id for group in first], [group.group_id for group in second])
        self.assertEqual(
            {"src/cache.py", "src/parser.py", "tests/test_parser.py"},
            {path for group in first for path in group.paths},
        )
        self.assertEqual(3, sum(len(group.paths) for group in first))
        self.assertTrue(any(
            group.paths == ("src/parser.py", "tests/test_parser.py") for group in first
        ))

    def test_planner_respects_file_and_token_limits(self):
        paths = ["src/a.py", "src/b.py", "src/c.py", "src/d.py"]
        groups = ChangePlanner(max_files=2, max_tokens=64).plan(change_for(paths))
        self.assertEqual(2, len(groups))
        self.assertTrue(all(len(group.paths) <= 2 for group in groups))
        self.assertTrue(all(group.estimated_tokens <= group.token_budget for group in groups))
        self.assertEqual({"src/a.py", "src/b.py", "src/c.py", "src/d.py"}, {
            path for group in groups for path in group.paths
        })

    def test_pairing_keeps_first_available_test_in_path_order(self):
        paths = [
            "src/one/auth.py", "src/two/auth.py",
            "tests/auth_test.py", "tests/test_auth.py",
        ]
        groups = ChangePlanner().plan(change_for(reversed(paths)))
        self.assertEqual(
            [("src/one/auth.py", "tests/auth_test.py"),
             ("src/two/auth.py", "tests/test_auth.py")],
            [group.paths for group in groups],
        )

    def test_pairing_does_not_try_a_later_match_when_first_exceeds_budget(self):
        change = ChangeSet(BASE, HEAD, (
            ChangedFile("src/auth.py", (1,)),
            ChangedFile("tests/auth_test.py", (1, 2, 3)),
            ChangedFile("tests/test_auth.py", (1,)),
        ))
        groups = ChangePlanner(max_tokens=64).plan(change)
        self.assertNotIn("source-and-test", [group.reason for group in groups])

    def test_oversized_file_uses_singleton_budget_fallback(self):
        groups = ChangePlanner(max_files=2, max_tokens=64).plan(
            change_for(["src/large.py", "src/small.py"], added_lines=4)
        )
        self.assertEqual(2, len(groups))
        self.assertEqual(("src/large.py",), groups[0].paths)
        self.assertEqual("oversized-file", groups[0].reason)
        self.assertEqual(64, groups[0].token_budget)
        self.assertGreater(groups[0].estimated_tokens, groups[0].token_budget)

    def test_call_target_preserves_pairs_and_never_overrides_hard_limits(self):
        paths = ["lib/a.py", "tests/test_a.py", "api/b.py", "other/c.py", "d/e.py", "vendor/f.py"]
        change = change_for(paths)
        planner = ChangePlanner(max_files=3, max_tokens=96)
        self.assertEqual(planner.plan(change), planner.plan(change, target_groups=10))
        groups = planner.plan(change, target_groups=1)
        self.assertGreater(len(groups), 1)
        self.assertCountEqual([p for g in groups for p in g.paths], paths[:-1])
        self.assertTrue(any({"lib/a.py", "tests/test_a.py"}.issubset(g.paths) for g in groups))
        self.assertTrue(all(len(g.paths) <= 3 and g.estimated_tokens <= 96 for g in groups))
        self.assertEqual(groups, planner.plan(change_for(reversed(paths)), target_groups=1))
        huge = planner.plan(change_for(paths, added_lines=8), target_groups=1)
        self.assertTrue(all(g.reason == "oversized-file" and len(g.paths) == 1 for g in huge))

    def test_large_removals_count_towards_group_size_even_with_few_additions(self):
        paths = [f"{module}/{name}.py" for module in "abc" for name in "xy"]
        change = change_for(paths)
        costs = {"a/x.py": 190, "a/y.py": 180}
        groups = ChangePlanner(max_tokens=300).plan(change, target_groups=2, patch_tokens=costs)
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(len(set(group.paths) & set(costs)) == 1 for group in groups))
        self.assertEqual(sum(g.estimated_tokens for g in groups), 370 + 4 * 32)

    def test_oversized_singleton_counts_against_the_call_target(self):
        change = change_for(["a/x.py", "b/y.py", "c/z.py"])
        groups = ChangePlanner(max_tokens=100).plan(change, target_groups=2, patch_tokens={"a/x.py": 101})
        self.assertEqual([group.paths for group in groups], [("a/x.py",), ("b/y.py", "c/z.py")])

    def test_planner_rejects_invalid_limits(self):
        with self.assertRaises(ValueError):
            ChangePlanner(max_files=0)
        with self.assertRaises(ValueError):
            ChangePlanner(max_tokens=0)


if __name__ == "__main__":
    unittest.main()
