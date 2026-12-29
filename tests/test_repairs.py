"""Human-controlled patch previews. Only our static checker runs, never project code."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from evoagent.service import ReviewService
from test_behavior import BEFORE, AFTER, CALLER
from test_operations import local_settings
from test_source_snapshot import History


class RepairFlow(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = root / "repo"
        repo.mkdir()
        self.git = History(repo)
        self.base = self.git.commit(**{"app/items.py": BEFORE, "app/main.py": CALLER})
        self.head = self.git.commit(**{"app/items.py": AFTER})
        self.diff = self.git.diff(self.base, self.head)
        config = {"tenants": {"team": {"repositories": {
            "org/app": {"checkout": str(repo), "rules": {"allow_repair": True}}}}}}
        policy = root / "policy.json"
        policy.write_text(json.dumps(config), encoding="utf8")
        self.service = ReviewService(local_settings(root, review_engine="local", policy_file=str(policy),
                                      repair_test_command="never-run-repository-code"))
        self.addCleanup(self.service.close)
        self.service.github = Mock()
        review = self.service.create_review("org/app", self.diff, 12, tenant_id="team",
                                             base_sha=self.base, head_sha=self.head)
        self.task_id = review["task_id"]
        self.finding_id = review["report"]["findings"][0]["gate"]["finding_id"]
        self.store = self.service.store

    def preview(self, proposal=None):
        return self.service.create_fix(self.task_id, "team", "reviewer", self.finding_id, proposal)

    def approve(self, preview):
        return self.service.approve_fix("team", "maintainer", preview["id"], preview["digest"],
                                        preview["head_sha"], "Restore the empty-list contract")

    def test_preview_does_not_write_or_verify_and_approval_only_runs_trusted_checks(self):
        with self.assertRaises(PermissionError):
            self.preview()
        self.store.grant_repository("team", "org/app", True)
        with patch("evoagent.repairs.verify") as checker:
            preview = self.preview()
            checker.assert_not_called()
        self.assertEqual(preview["state"], "preview")
        self.assertIn("+    if not items: return None", preview["patch"])
        self.assertEqual(self.preview()["id"], preview["id"])
        with self.assertRaises(ValueError):
            self.approve(dict(preview, digest="0"*64))
        with self.assertRaises(ValueError):
            self.approve(dict(preview, head_sha=self.base))
        self.assertEqual(self.store.repairs.get("team", preview["id"])["state"], "preview")
        verified = self.approve(preview)
        self.assertEqual(verified["state"], "verified")
        self.assertFalse(verified["written"])
        self.assertEqual(verified["checks"]["witnesses"], 1)
        self.assertEqual(verified["checks"]["mode"], "isolated-static")
        with patch("evoagent.repairs.verify") as checker:
            self.assertEqual(self.approve(preview), verified)
            checker.assert_not_called()
        self.assertEqual(self.git.git("status", "--porcelain"), "")
        self.assertEqual(self.git.git("rev-parse", "HEAD").strip(), self.head)
        self.assertFalse(self.service.github.mock_calls)
        audit = self.store.list_audit("team")
        self.assertEqual([e["action"] for e in audit], ["repair.verified", "repair.preview", "repository.grant"])
        self.assertNotIn("items[0]", json.dumps(audit))

    def test_failed_check_and_wrong_scope_cannot_be_approved(self):
        self.store.grant_repository("team", "org/app", True)
        proposal = self.preview()["patch"]
        for bad in (proposal.replace("items.py", "other.py"), "no patch", proposal * 2,
                    proposal.replace("return items[0]", "return stale")):
            with self.subTest(patch=bad), self.assertRaises(ValueError):
                self.preview(bad)
        for change in ("pass", "return 9", "return !", "log(items)"):
            with self.subTest(change=change):
                candidate = self.preview(proposal.replace("return None", change))
                result = self.approve(candidate)
                self.assertEqual(result["state"], "failed")
                self.assertFalse(result["written"])
        self.assertFalse(self.service.github.mock_calls)

    def test_remote_head_moves_during_approval_or_checker_times_out(self):
        from subprocess import TimeoutExpired
        self.store.grant_repository("team", "org/app", True)
        self.store.update_task_input(self.task_id, {"github_revision": [self.base, self.head]})
        current = {"base": {"sha": self.base}, "head": {"sha": self.head}, "state": "open"}
        self.service.github.get_pull_request.side_effect = [
            current, current, dict(current, head={"sha": self.base}), current, current,
        ]
        preview = self.preview()
        with self.assertRaisesRegex(ValueError, "stale"):
            self.approve(preview)
        self.assertEqual(self.service.github.get_pull_request.call_count, 3)
        self.assertEqual(self.store.repairs.get("team", preview["id"])["state"], "preview")
        with patch("evoagent.repairs.subprocess.run", side_effect=TimeoutExpired("checker", 1)):
            from evoagent.repairs import verify
            self.assertFalse(verify("", "", "", [], 1)["passed"])
        for name in ("create_branch", "update_file", "create_review", "download_repo_archive"):
            getattr(self.service.github, name).assert_not_called()

    def test_repair_must_preserve_independent_passing_calls_through_other_files(self):
        self.store.grant_repository("team", "org/app", True)
        base = self.git.commit(**{
            "app/items.py": BEFORE,
            "app/service.py": "from .items import first\ndef load(items):\n    return first(items)\n",
            "app/test_service.py": "from .service import load\ndef test_full():\n    assert load([7]) == 7\n",
        })
        head = self.git.commit(**{"app/items.py": AFTER})
        review = self.service.create_review("org/app", self.git.diff(base, head), 13, tenant_id="team",
                                            base_sha=base, head_sha=head)
        self.task_id = review["task_id"]
        self.finding_id = review["report"]["findings"][0]["gate"]["finding_id"]
        original = self.preview()
        broken = self.preview(original["patch"].replace("if not items:", "if True:"))
        failed = self.approve(broken)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["checks"]["reason"], "existing-contract-broken")
        self.assertFalse(failed["written"])
        success = self.approve(original)
        self.assertEqual(success["state"], "verified")
        self.assertEqual(success["checks"]["witnesses"], 2)
        self.assertFalse(success["written"])

    def test_cross_function_edit_fails_even_when_triggering_input_is_restored(self):
        self.store.grant_repository("team", "org/app", True)
        patch = self.preview()["patch"] + "@@ -2,0 +4 @@\n+another = 1\n"
        result = self.approve(self.preview(patch))
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["checks"]["reason"], "outside-selected-function")

    def test_explicit_grant_revision_and_confirmed_evidence_are_required(self):
        self.store.grant_repository("team", "org/app", True)
        with self.assertRaises(ValueError):
            self.service.create_fix(self.task_id, "team", "reviewer", "unknown")
        preview = self.preview()
        with self.assertRaises(PermissionError):
            self.store.repairs.get("someone-else", preview["id"])
        self.store.grant_repository("team", "org/app", False)
        with self.assertRaises(PermissionError):
            self.approve(preview)
        self.store.grant_repository("team", "org/app", True)
        self.store.create("later", "org/app", 12, {"head_sha": self.base}, "team")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.approve(preview)
