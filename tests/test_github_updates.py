import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from evoagent.service import ReviewService
from github_fixtures import trusted_pull
from test_operations import local_settings
from test_diagnostics import DIFF, SHA, sarif


class GitHubUpdates(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        policy = root / "review.json"
        policy.write_text(json.dumps({"defaults": {"allow_checks": True, "allow_comments": True}}))
        self.service = ReviewService(local_settings(root, review_engine="local", policy_file=str(policy),
                                                    github_app_slug="fixture", auto_post_review=True))
        self.addCleanup(self.service.close)
        self.client = Mock()
        self.service.github_client_for_installation = lambda *_: self.client
        self.now = 1000
        self.service.publisher.clock = lambda: self.now
        self.pull = {"base": {"sha": "b"*40}, "head": {"sha": SHA}, "number": 7, "state": "open"}
        self.client.get_pull_request.return_value = self.pull
        self.client.fetch_diff.return_value = DIFF
        self.comments = []
        self.checks = []
        self.client.list_review_comments.return_value = self.comments
        self.client.list_check_runs.return_value = self.checks
        self.client.create_review.side_effect = self.review
        with patch.object(self.service.queue, "submit"):
            self.task = self.service.enqueue_review("org/app", DIFF, 7, base_sha="b"*40, head_sha=SHA,
                                                    github_issue_url="fixture", sarif=sarif())["task_id"]
        self.service._process_queued({"task_id": self.task, "tenant_id": "default"})

    def review(self, repository, number, payload):
        for c in payload["comments"]:
            self.comments.append({**c, "id": 11, "commit_id": SHA, "user": {"login": "fixture[bot]"}})
        return {"id": 88}

    def command(self, action, cid=21):
        return self.service.handle_github_comment({
            "action": "created", "repository": {"full_name": "org/app"},
            "pull_request": self.pull,
            "comment": {"body": "/diffledger " + action, "user": {"login": "sam", "type": "User"},
                        "id": cid, "author_association": "MEMBER", "in_reply_to_id": 11},
        }, str(cid), "0"*64)

    def drain(self):
        for _ in range(8):
            if not self.service.publisher.run_one():
                return
        self.fail("publication polling did not quiesce")

    def test_review_queued_under_an_older_policy_is_not_disclosed_later(self):
        from evoagent.review.policy import Policies

        self.service.policies = Policies({"defaults": {"local_only": ["*"]}})
        self.drain()
        self.client.create_review.assert_not_called()
        self.client.create_check_run.assert_not_called()
        self.assertEqual(self.service.store.publications.get(self.task)["status"], "SKIPPED")
        self.assertEqual(self.service.store.updates.for_task(self.task, "default")[0]["status"], "skipped")

    def test_inflight_observability_distinguishes_leases_receipts_and_completed_writes(self):
        store = self.service.store
        task = store.publications.claim(self.now, 60)
        check = store.updates.claim(self.now, 60)
        stats = self.service.operations("default")
        self.assertEqual(stats["pending_publications"], 1)
        self.assertEqual(stats["pending_github_updates"], 1)
        self.assertEqual(self.service.operations("other")["pending_github_updates"], 0)
        self.assertTrue(store.publications.begin_send(task, self.now, 10, "receipt", ["finding"]))
        self.assertTrue(store.updates.sending(check, self.task, SHA, self.now))
        self.assertEqual(self.service.operations("default")["awaiting_receipts"], 2)
        store.updates.finish(check, "uncertain")
        store.publications.finish(task, "PUBLISHED")
        stats = self.service.operations("default")
        self.assertEqual((stats["pending_publications"], stats["pending_github_updates"]), (0, 0))
        self.assertEqual(stats["published_window"], 1)
        self.assertEqual(stats["uncertain_window"], 1)
        self.assertIn("publication-uncertain", stats["active_alerts"])
        self.assertEqual(self.service.operations("other")["uncertain_window"], 0)
        with patch("time.time", return_value=2**34):
            later = self.service.operations("default")
        self.assertEqual(later["uncertain_window"], 0)
        self.assertNotIn("publication-uncertain", later["active_alerts"])

    def test_check_is_revision_bound_and_does_not_approve_open_findings(self):
        self.drain()
        self.client.create_check_run.assert_called_once()
        payload = self.client.create_check_run.call_args.args[1]
        self.assertEqual(payload["head_sha"], SHA)
        self.assertEqual(payload["external_id"], self.task)
        self.assertEqual(payload["conclusion"], "neutral")
        self.assertIn("1/1", payload["output"]["summary"])
        self.assertIn("ARG-CHECK", payload["output"]["summary"])
        self.assertNotIn("calculate()", str(payload))

    def test_explain_and_false_positive_are_linked_and_idempotent(self):
        self.drain()
        self.command("explain")
        self.drain()
        self.assertTrue(self.command("explain")["duplicate"])
        self.command("false-positive", 22)
        self.drain()
        self.assertEqual(self.client.reply_to_comment.call_count, 2)
        call = self.client.reply_to_comment.call_args_list[0].args
        self.assertEqual(call[:3], ("org/app", 7, 11))
        self.assertIn(SHA[:12], call[3])
        self.assertIn("ARG-CHECK", call[3])
        label, = self.service.store.inbox.labels("default")
        self.assertEqual((label["task_id"], label["category"]), (self.task, "false_positive"))
        self.assertEqual(label["actor"], "github:sam")

    def test_stale_or_unrelated_sources_cannot_launch_another_review(self):
        self.drain()
        self.pull["head"]["sha"] = "c"*40
        self.command("recheck")
        self.drain()
        self.assertIn("outdated", self.client.reply_to_comment.call_args.args[-1])
        self.assertEqual(len(self.service.store.list_tasks()), 1)
        self.comments[0]["user"]["login"] = "other"
        self.command("false-positive", 23)
        self.drain()
        self.assertFalse(self.service.store.inbox.labels("default"))

    def test_recheck_creates_exactly_one_new_full_task_on_redelivery(self):
        self.drain()
        self.command("recheck")
        self.command("recheck")
        self.drain()
        tasks = self.service.store.list_tasks()
        self.assertEqual(len(tasks), 2)
        child = next(t for t in tasks if t["id"] != self.task)
        options = self.service.store.get(child["id"])["input"]
        self.assertEqual(options["recheck_of"], self.task)
        self.assertEqual(options["github_revision"], ["b"*40, SHA])
        self.assertEqual(self.service.store.dispatch.get(child["id"])["status"], "ready")

    def test_timeout_reconciles_check_and_reply_without_duplicate_post(self):
        def create(_, payload):
            self.checks.append({**payload, "id": 10})
            raise TimeoutError

        def answer(_, number, parent, text):
            self.comments.append({"id": 90, "body": text, "in_reply_to_id": parent,
                                  "user": {"login": "fixture[bot]"}})
            raise TimeoutError

        self.client.create_check_run.side_effect = create
        self.client.reply_to_comment.side_effect = answer
        self.drain()
        self.command("explain")
        self.drain()
        self.now += 500
        self.drain()
        self.assertEqual(self.client.create_check_run.call_count, 1)
        self.assertEqual(self.client.reply_to_comment.call_count, 1)
        result = self.service.store.updates.for_task(self.task, "default")
        self.assertEqual(len(result), 2)
        self.assertEqual({item["status"] for item in result}, {"published"})

    def test_reply_with_no_visible_receipt_never_blindly_retries_the_write(self):
        self.drain()
        self.command("explain")
        self.client.reply_to_comment.side_effect = TimeoutError
        for _ in range(5):
            self.drain()
            self.now += 500
        self.assertEqual(self.client.reply_to_comment.call_count, 1)
        jobs = self.service.store.updates.for_task(self.task, "default")
        self.assertEqual([j["status"] for j in jobs if j["kind"] == "explain"], ["uncertain"])

    def test_webhook_losing_eligibility_during_preparation_stops_both_writes(self):
        self.service.store.update_task_input(self.task, {"github_revision": ["b"*40, SHA]})
        current = trusted_pull("Org/App", 7, "b"*40, SHA)
        draft = dict(current, draft=True)
        self.client.get_pull_request.side_effect = [current, draft, draft]
        self.drain()
        self.client.create_review.assert_not_called()
        self.client.create_check_run.assert_not_called()
        self.assertEqual(self.client.get_pull_request.call_count, 3)

    def test_stale_head_skips_both_primary_review_and_check(self):
        self.pull["head"]["sha"] = "f"*40
        self.drain()
        self.client.create_review.assert_not_called()
        self.client.create_check_run.assert_not_called()

    def test_untrusted_commands_and_unbound_installations_are_not_queued(self):
        comment = {"body": "/diffledger recheck", "id": 42, "in_reply_to_id": 55,
                   "user": {"login": "guest", "type": "User"}, "author_association": "NONE"}
        event = {"comment": comment, "action": "created", "repository": {"full_name": "org/app"},
                 "pull_request": self.pull}
        with self.assertRaises(PermissionError):
            self.service.handle_github_comment(event, "delivery", "digest")
        comment["author_association"] = "MEMBER"
        event["installation"] = {"id": 30}
        with self.assertRaises(PermissionError):
            self.service.handle_github_comment(event, "delivery", "digest")
        self.drain()
        self.client.reply_to_comment.assert_not_called()

    def test_coverage_and_status_never_approve_an_incomplete_run(self):
        from evoagent.github_updates import check_preview
        task = self.service.store.get(self.task)
        task["report"]["findings"] = []
        self.assertEqual(check_preview(task)["conclusion"], "success")
        task["report"]["execution"]["coverage"].update(status="partial", reasons=["time-budget"])
        self.assertEqual(check_preview(task)["conclusion"], "neutral")
        self.assertIn("time-budget", check_preview(task)["output"]["summary"])
        task["state"] = "FAILED"
        self.assertEqual(check_preview(task)["conclusion"], "failure")
