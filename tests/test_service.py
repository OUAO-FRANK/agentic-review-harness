import os
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import Mock

from evoagent.config import Settings
from evoagent.service import ReviewService
from agentic_fake import enable_agentic_service


class ServiceTests(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.settings = Settings(
            host="127.0.0.1", port=8080, db_path=self.path, max_diff_bytes=10000,
            max_steps=8, timeout_seconds=10, llm_base_url="", llm_api_key="", llm_model="",
            github_webhook_secret="", github_token="", auto_post_review=False,
        )

    def tearDown(self):
        os.unlink(self.path)

    def test_queued_pr_review_reconciles_comments_after_ambiguous_write(self):
        service = enable_agentic_service(
            ReviewService(replace(self.settings, auto_post_review=True))
        )
        self.addCleanup(service.queue.close)
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n"
        url = "https://api.github.com/repos/org/repo/pulls/1"
        task_id, _ = service._create_deferred_task(
            "org/repo", 1, "github-webhook", "default", {"diff_url": url}
        )
        client = Mock()
        client.get_pull_request.return_value = {
            "state": "open", "base": {"sha": "a" * 40}, "head": {"sha": "b" * 40},
        }
        client.fetch_diff.return_value = diff
        posted = []
        client.list_review_comments.return_value = []
        client.list_reviews.side_effect = lambda *_: posted.copy()

        def accept_then_timeout(_repository, _number, review):
            posted.append(review)
            raise TimeoutError("response lost after review was accepted")

        client.create_review.side_effect = accept_then_timeout
        service.github = client
        payload = {
            "task_id": task_id, "repository": "org/repo", "pull_request": 1,
            "diff_url": url, "github_issue_url": "https://api.github.com/repos/org/repo/issues/1",
        }
        service._process_queued(payload)
        saved = service.store.get(task_id)
        self.assertEqual("SUCCESS", saved["state"])
        self.assertTrue(saved["report"]["findings"])
        self.assertEqual("PENDING", service.store.publications.get(task_id)["status"])
        client.create_review.assert_not_called()

        service.publisher.clock = lambda: 100
        self.assertTrue(service.publisher.run_one())
        self.assertEqual("SENDING", service.store.publications.get(task_id)["status"])
        restarted = ReviewService(replace(self.settings, auto_post_review=True))
        self.addCleanup(restarted.queue.close)
        restarted.github = client
        restarted.publisher.clock = lambda: 160
        self.assertTrue(restarted.publisher.run_one())
        self.assertEqual("PUBLISHED", restarted.store.publications.get(task_id)["status"])
        client.create_review.assert_called_once()
        self.assertTrue(posted)
        self.assertEqual({("a.py", 1, "RIGHT")}, {
            (comment["path"], comment["line"], comment["side"])
            for comment in posted[0]["comments"]
        })

    def test_end_to_end_review(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n"
        service = enable_agentic_service(ReviewService(self.settings))
        result = service.create_review("org/repo", diff, 1)
        task = service.store.get(result["task_id"])
        service.queue.close()
        self.assertEqual("SUCCESS", result["state"])
        self.assertEqual("SEC-EVAL", result["report"]["findings"][0]["rule_id"])
        self.assertEqual("agentic", result["report"]["run_mode"]["effective"])
        self.assertEqual(
            "ACTIVE",
            result["report"]["collaboration"]["finding_lifecycle"][0]["status"],
        )
        self.assertEqual(
            result["report"]["collaboration"]["finding_lifecycle"],
            task["report"]["collaboration"]["finding_lifecycle"],
        )
        self.assertEqual(
            ["lead", "security", "correctness-reliability", "critic"],
            result["report"]["collaboration"]["roles"],
        )
        self.assertEqual(5, result["report"]["execution"]["llm_calls"])
        self.assertEqual("normal", result["report"]["collaboration"]["risk_level"])
        role_calls = {}
        for call in result["report"]["execution"]["model_call_log"]:
            role_calls[call["role"]] = role_calls.get(call["role"], 0) + 1
        self.assertEqual({
            "lead": 2, "security": 1,
            "correctness-reliability": 1, "critic": 1,
        }, role_calls)
        self.assertEqual(0, result["report"]["collaboration"]["revision_rounds"])
        self.assertGreater(result["report"]["execution"]["tool_calls"], 0)
        self.assertEqual([], task["collaboration"])
        self.assertNotIn("base_sha", task["input"])
        self.assertNotIn("head_sha", task["input"])

    def test_sync_review_stores_the_normalized_revision_pair_with_the_diff(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+value = 1\n"
        service = enable_agentic_service(ReviewService(self.settings))
        try:
            result = service.create_review("org/repo", diff, base_sha="A" * 40, head_sha="B" * 40)
            task_id = result["task_id"]
            task_input = service.store.get(task_id)["input"]
            self.assertEqual(("a" * 40, "b" * 40), (task_input["base_sha"], task_input["head_sha"]))
            self.assertEqual(diff, service.store.get_task_payload(task_id))
        finally:
            service.queue.close()

    def test_invalid_revision_pairs_are_rejected_before_saving_any_task(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+value = 1\n"
        service = enable_agentic_service(ReviewService(self.settings))
        try:
            for submit in (service.create_review, service.enqueue_review):
                for revisions in (
                    {"base_sha": "a" * 40},
                    {"head_sha": "b" * 40},
                    {"base_sha": "g" * 40, "head_sha": "b" * 40},
                    {"base_sha": "a" * 40, "head_sha": ""},
                ):
                    with self.subTest(submit=submit.__name__, revisions=revisions):
                        with self.assertRaisesRegex(ValueError, "40-character hex"):
                            submit("org/repo", diff, **revisions)
            self.assertEqual([], service.store.list_tasks())
        finally:
            service.queue.close()

    def test_rejects_large_diff(self):
        service = enable_agentic_service(ReviewService(self.settings))
        with self.assertRaises(ValueError):
            service.create_review("org/repo", "x" * 10001)

    def test_completed_review_feedback_is_persisted_and_listed_per_task(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+eval(data)\n"
        service = enable_agentic_service(ReviewService(self.settings))
        result = service.create_review("org/repo", diff, 1)
        task_id = result["task_id"]

        feedback = service.record_feedback(
            task_id, "false_positive", result["report"]["findings"][0], "不是实际风险",
        )

        self.assertEqual({"recorded": True, "category": "false_positive"}, feedback)
        cases = service.store.list_task_failure_cases(task_id, "default")
        self.assertEqual(1, len(cases))
        self.assertEqual("false_positive", cases[0]["category"])
        self.assertEqual("SEC-EVAL", cases[0]["payload"]["finding"]["rule_id"])
        service.queue.close()


if __name__ == "__main__":
    unittest.main()
