import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from diffledger.cli import main
from evoagent.service import ReviewService
from test_operations import local_settings

ADDED = "--- a/demo.py\n+++ b/demo.py\n@@ -1 +1 @@\n-old\n+new\n"
REMOVED = "--- a/removed.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-return []\n"
RENAME = "diff --git a/first.py b/last.py\nsimilarity index 100%\nrename from first.py\nrename to last.py\n"
BINARY = "diff --git a/chart.png b/chart.png\nBinary files a/chart.png and b/chart.png differ\n"


class ReviewCoverageTests(unittest.TestCase):
    def test_check_stays_neutral_for_mixed_binary_or_policy_exclusions(self):
        from evoagent.github_updates import check_preview
        from evoagent.review.coverage import coverage

        for diff, exclusions in ((ADDED + BINARY, {}),
                                 (ADDED + ADDED.replace("demo.py", "private.py"), {"private.py": "policy"})):
            with self.subTest(exclusions=exclusions):
                stats = coverage(diff, ["demo.py"], excluded=exclusions)
                task = {"id": "test", "state": "SUCCESS", "input": {},
                        "report": {"findings": [], "execution": {"coverage": stats}}}
                preview = check_preview(task)
                self.assertEqual("neutral", preview["conclusion"])
                self.assertIn("partial", preview["output"]["title"])
                self.assertIn("excluded 1", preview["output"]["summary"])
                self.assertIn("1/2", preview["output"]["summary"])

    def test_inventory_keeps_binary_and_removed_paths_and_detects_truncation(self):
        from evoagent.review.coverage import coverage
        report = coverage(ADDED + REMOVED + RENAME + BINARY, ["demo.py", "removed.py"])
        self.assertEqual(report["status"], "partial")
        self.assertEqual((report["reviewed"], report["total"]), (1, 4))
        by_name = {p["path"]: p for p in report["files"]}
        self.assertEqual(by_name["removed.py"]["reason"], "deletion-needs-context")
        self.assertEqual(by_name["last.py"]["previous"], "first.py")
        self.assertEqual(by_name["chart.png"]["status"], "excluded")
        truncated = coverage(ADDED.replace("+1 @@", "+1,2 @@"), ["demo.py"])
        self.assertEqual(truncated["status"], "partial")
        self.assertIn("malformed-diff", truncated["reasons"])

    def test_large_review_and_exclusions_never_claim_unvisited_files(self):
        from evoagent.review.coverage import coverage
        paths = [f"a{i}.py" for i in range(305)]
        diff = "".join(ADDED.replace("demo.py", p) for p in paths)
        report = coverage(diff, paths[:300])
        self.assertEqual(report["reviewed"], 300)
        self.assertEqual(report["total"], 305)
        self.assertEqual(report["files"][-1]["status"], "unreviewed")
        self.assertEqual(coverage(BINARY, [])["status"], "excluded")

    def test_local_service_and_cli_share_the_same_detailed_review_without_a_model(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch("evoagent.service.JsonChatClient", side_effect=AssertionError("model call")):
            service = ReviewService(local_settings(root, review_engine="local"))
            self.addCleanup(service.close)
            for diff in (ADDED, REMOVED, RENAME, BINARY):
                out = io.StringIO()
                self.assertEqual(main(["review", "--detailed", "--format", "json"],
                                      stdin=io.StringIO(diff), stdout=out), 0)
                report = service.create_review("team/repo", diff, 5)["report"]
                other = json.loads(out.getvalue())
                for key in ("coverage", "revision"):
                    self.assertEqual(other["execution"][key], report["execution"][key])
                self.assertEqual(report["run_mode"]["effective"], "local")
                self.assertEqual(report["execution"]["llm_calls"], 0)
                if diff != ADDED:
                    self.assertEqual(report["risk"], "unknown")
                    self.assertNotIn("no actionable issue", report["summary"])

    def test_rename_preserves_real_directories_named_a_and_b(self):
        from evoagent.review.coverage import inventory
        change = RENAME.replace("rename from first", "rename from a/first").replace(
            "rename to last", "rename to b/last")
        self.assertEqual(inventory(change), [{"kind": "rename", "previous": "a/first.py", "path": "b/last.py"}])
