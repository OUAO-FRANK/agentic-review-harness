from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def workflow(filename):
    return yaml.load((WORKFLOWS / filename).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


class WorkflowTrustTests(unittest.TestCase):
    def test_pr_request_has_no_secrets_permissions_checkout_or_outputs(self):
        spec = workflow("flash-request.yml")
        self.assertEqual(set(spec["on"]), {"pull_request"})
        trigger = spec["on"]["pull_request"]
        self.assertEqual(trigger["branches"], ["main"])
        self.assertEqual(set(trigger["types"]), {"opened", "reopened", "synchronize", "ready_for_review"})
        self.assertEqual(spec["permissions"], {})
        self.assertNotIn("secrets.", str(spec))
        job = spec["jobs"]["request"]
        self.assertNotIn("environment", job)
        self.assertNotIn("permissions", job)
        self.assertIn("head.repo.full_name == github.repository", job["if"])
        self.assertIn("pull_request.draft == false", job["if"])
        self.assertEqual(job["steps"], [{"run": "echo 'Review requested'"}])

    def test_only_trusted_main_code_runs_with_the_environment_key(self):
        spec = workflow("flash-review.yml")
        self.assertEqual(spec["on"], {"workflow_run": {
            "workflows": [workflow("flash-request.yml")["name"]], "types": ["completed"],
        }})
        self.assertIn("workflow_run.pull_requests[0].number", spec["concurrency"]["group"])
        self.assertEqual(spec["concurrency"]["cancel-in-progress"], "false")
        job = spec["jobs"]["review"]
        self.assertEqual(job["environment"]["name"], "diffledger-flash")
        self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "write"})
        for guard in ("head_repository.full_name == github.repository", "conclusion == 'success'",
                      "event == 'pull_request'", "path == '.github/workflows/flash-request.yml'"):
            self.assertIn(guard, job["if"])
        steps = job["steps"]
        checkout = steps[0]
        self.assertEqual(checkout["with"], {"ref": "refs/heads/main", "persist-credentials": "false"})
        for step in steps:
            if "uses" in step:
                self.assertRegex(step["uses"], r"^actions/(checkout|setup-python)@[a-f0-9]{40}$")
            self.assertNotIn("${{", step.get("run", ""))
        self.assertEqual(steps[-1]["run"], "python -B -E -m diffledger.github_review")
        self.assertEqual(steps[-1]["env"], {
            "GITHUB_TOKEN": "${{ github.token }}",
            "DIFFLEDGER_REVIEW_API_KEY": "${{ secrets.DIFFLEDGER_REVIEW_API_KEY }}",
            "DIFFLEDGER_REVIEW_BASE_URL": "${{ secrets.DIFFLEDGER_REVIEW_BASE_URL }}",
            "DIFFLEDGER_REVIEW_MODEL": "${{ secrets.DIFFLEDGER_REVIEW_MODEL }}",
            "DIFFLEDGER_REVIEW_PRIVATE_TERMS": "${{ secrets.DIFFLEDGER_REVIEW_PRIVATE_TERMS }}",
        })
        self.assertNotIn("secrets.", str(steps[:-1]))


class ReviewRequestTests(unittest.TestCase):
    def setUp(self):
        self.repo = "owner/repo"
        self.head = "a" * 40
        self.pull = {"number": 4, "head": {"sha": self.head}, "base": {"ref": "main"}}
        self.run = {
            "event": "pull_request", "conclusion": "success", "path": ".github/workflows/flash-request.yml",
            "repository": {"full_name": self.repo}, "head_repository": {"full_name": self.repo},
            "head_sha": self.head, "pull_requests": [self.pull],
        }

    def request(self, **overrides):
        from diffledger.github_review import review_request
        return review_request({
            "repository": {"full_name": self.repo}, "action": "completed",
            "workflow_run": {**self.run, **overrides},
        }, self.repo)

    def test_only_consumes_the_dedicated_environment_key(self):
        from diffledger.github_review import main

        event = {"repository": {"full_name": self.repo}, "action": "completed", "workflow_run": self.run}
        env = {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": "event.json",
               "GITHUB_REPOSITORY": self.repo, "GITHUB_TOKEN": "github-fixture",
               "DIFFLEDGER_FLASH_KEY": "legacy-fixture"}
        for key in ("review-fixture", ""):
            settings = {**env, "DIFFLEDGER_REVIEW_API_KEY": key} if key else env
            with (self.subTest(configured=bool(key)), patch.dict(os.environ, settings, clear=True),
                  patch.object(Path, "read_text", return_value=json.dumps(event)),
                  patch("diffledger.github_review.review_pull_request", return_value="published") as review,
                  redirect_stdout(io.StringIO()) as log):
                main()
                self.assertEqual(review.call_args.args[4], key)
                self.assertNotIn("DIFFLEDGER_REVIEW_API_KEY", os.environ)
                self.assertNotIn("fixture", log.getvalue())

    def test_uses_upstream_pr_sha_not_default_branch_sha(self):
        self.assertEqual(self.request(), (4, self.head))

    def test_rejects_unrelated_events_untrusted_runs_and_ambiguous_pr_links(self):
        from diffledger.github_review import ReviewError
        for key, value in [
            ("event", "push"), ("conclusion", "failure"), ("path", ".github/workflows/other.yml"),
            ("head_repository", None), ("head_repository", {"full_name": "owner/fork"}),
            ("repository", {"full_name": "owner/fork"}), ("head_sha", "b" * 40),
            ("pull_requests", []), ("pull_requests", [self.pull, {**self.pull, "number": 5}]),
            ("pull_requests", [{**self.pull, "base": {"ref": "develop"}}]),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ReviewError):
                self.request(**{key: value})
