from pathlib import Path
import unittest

import yaml


class WorkflowTrustTests(unittest.TestCase):
    def test_only_trusted_main_code_runs_with_the_environment_key(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/flash-review.yml"
        spec = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertEqual(set(spec["on"]), {"pull_request_target"})
        trigger = spec["on"]["pull_request_target"]
        self.assertEqual(trigger["branches"], ["main"])
        self.assertEqual(set(trigger["types"]), {"opened", "reopened", "synchronize", "ready_for_review"})
        self.assertIn("pull_request.number", spec["concurrency"]["group"])
        self.assertEqual(spec["concurrency"]["cancel-in-progress"], "false")
        job = spec["jobs"]["review"]
        self.assertEqual(job["environment"]["name"], "diffledger-flash")
        self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "write"})
        self.assertIn("head.repo.full_name == github.repository", job["if"])
        self.assertIn("pull_request.draft == false", job["if"])
        steps = job["steps"]
        checkout = steps[0]
        self.assertEqual(checkout["with"], {"ref": "refs/heads/main", "persist-credentials": "false"})
        for step in steps:
            if "uses" in step:
                self.assertRegex(step["uses"], r"^actions/(checkout|setup-python)@[a-f0-9]{40}$")
            self.assertNotIn("${{", step.get("run", ""))
        self.assertEqual(steps[-1]["run"], "python -B -E -m diffledger.github_review")
        self.assertEqual(steps[-1]["env"]["DIFFLEDGER_FLASH_KEY"], "${{ secrets.DIFFLEDGER_FLASH_KEY }}")
        self.assertNotIn("secrets.", str(steps[:-1]))
