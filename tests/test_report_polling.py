"""Run the dashboard regression where Node is available, with no JS dependencies."""

import shutil
import subprocess
import unittest
from pathlib import Path


class ReportPollingTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is optional for dashboard tests")
    def test_read_only_progress_and_uncertain_receipts(self):
        script = Path(__file__).with_name("report_polling.mjs")
        version = subprocess.check_output(["node", "--version"], text=True, timeout=10)
        if tuple(map(int, version.lstrip("v").split(".")[:2])) < (22, 7):
            self.skipTest("Node 22.7+ is needed to load the browser's ES modules")
        result = subprocess.run(["node", str(script)], check=False,
                                capture_output=True, encoding="utf8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
