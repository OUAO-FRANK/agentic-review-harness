"""Offline delivery and recovery using GitHub review receipts."""
from contextlib import redirect_stdout
from io import StringIO
from unittest import TestCase
from unittest.mock import Mock, patch

from diffledger.flash_review import FlashUnavailable
from diffledger.github_review import ReviewError, review_pull_request
from evoagent.github import GitHubClient
from test_github_flash_review import BASE, DIFF, HEAD, REPO, pull, report


FLASH = f"<!-- diffledger:flash:v1:{HEAD} -->"
STATIC = f"<!-- diffledger:static:v1:{HEAD} -->"


def receipt(marker=STATIC, review_id=71):
    return {"id": review_id, "state": "COMMENTED", "commit_id": HEAD, "body": marker + "\nSummary",
            "user": {"login": "github-actions[bot]", "id": 41898282}}


class FlashReceiptTests(TestCase):
    def setUp(self):
        self.log = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch("diffledger.github_review.time.sleep"))
        self.client = Mock(spec=GitHubClient)
        self.client.compare_commits.return_value = {}
        self.client.get_pull_request.return_value = pull()
        self.client.fetch_diff.return_value = DIFF
        self.receipts = []
        self.client.list_reviews.return_value = self.receipts
        self.engine = Mock(return_value=report())

    def review(self):
        return review_pull_request(self.client, REPO, 9, HEAD, "fixture", self.engine)

    def test_mixed_patch_recovers_from_provider_rejection_through_the_real_runner(self):
        from urllib.error import HTTPError

        from test_flash_review import DEPLOYMENT, ENDPOINT, MODEL, response

        self.enterContext(patch.dict("os.environ", DEPLOYMENT))

        # A documentation-only removal does not prevent review of an added code line.
        docs = "--- a/help.md\n+++ b/help.md\n@@ -1,2 +1 @@\n Keep\n-Remove\n"
        added = "value = eval(data)"
        self.client.fetch_diff.return_value = docs + DIFF.replace("+new", "+" + added)
        self.client.get_pull_request.return_value.update(changed_files=2, deletions=2)
        self.client.compare_commits.return_value = {"merge_base_commit": {"sha": BASE}}

        def read(repo, path, ref, **kwargs):
            if path != "bill.py":
                raise FileNotFoundError
            content = "old" if ref == BASE else added
            return dict(path=path, type="file", decoded_content=content + "\n")

        def create(repo, number, payload):
            self.receipts.append(dict(receipt(), body=payload["body"]))
            return self.receipts[0]

        def update(repo, number, review_id, body):
            self.assertEqual(self.receipts[0]["id"], review_id)
            self.receipts[0]["body"] = body
            return self.receipts[0]

        def run():
            return review_pull_request(self.client, REPO, 9, HEAD, "fixture")

        self.client.get_file.side_effect = read
        self.client.create_review.side_effect = create
        self.client.update_review.side_effect = update
        rejected = HTTPError("https://offline.invalid", 402, "private upstream message", {}, None)
        with patch("urllib.request.urlopen", side_effect=rejected) as request:
            self.assertEqual("published", run())
            self.assertEqual(1, request.call_count)
        self.assertIn("::warning::Flash unavailable (HTTP 402).", self.log.getvalue())
        self.assertNotIn("private upstream message", self.log.getvalue())
        first = self.receipts[0]["body"]
        self.assertTrue(first.startswith(STATIC))
        self.assertIn("Flash 未完成", first)
        self.assertIn("bill.py:1", first)
        self.assertNotIn("private upstream message", first)

        def wrong_model(request, timeout):
            from io import BytesIO
            import json

            reply = json.load(response(request, timeout))
            reply["model"] = "unexpected-deployment"
            return BytesIO(json.dumps(reply).encode())

        # A parseable reply from another model must not finalize the provisional receipt.
        with patch("urllib.request.urlopen", side_effect=wrong_model):
            self.assertEqual("already-static", run())
        self.assertEqual(first, self.receipts[0]["body"])
        self.client.update_review.assert_not_called()
        self.assertNotIn("unexpected-deployment", self.log.getvalue())

        with patch("urllib.request.urlopen", side_effect=response) as request:
            self.assertEqual("updated", run())
            self.assertGreater(request.call_count, 1)
            request.reset_mock()
            self.assertEqual("already-reviewed", run())
            request.assert_not_called()
        final, = self.receipts
        self.assertTrue(final["body"].startswith(FLASH))
        self.assertIn("## DiffLedger · DeepSeek V4 Flash", final["body"])
        self.assertIn("Flash calls=", self.log.getvalue())
        for private in (ENDPOINT, MODEL):
            self.assertNotIn(private, final["body"])
            self.assertNotIn(private, self.log.getvalue())
        self.assertNotIn("Flash 未完成", final["body"])
        self.assertIn("bill.py:1", final["body"])
        self.assertIn("1/2", final["body"])
        self.assertNotIn(added, final["body"])
        self.client.create_review.assert_called_once()
        self.client.update_review.assert_called_once()

    def test_static_receipt_survives_retry_then_upgrades_once(self):
        def post(repo, number, payload):
            self.assertEqual([], payload["comments"])
            self.assertEqual(STATIC, payload["body"].splitlines()[0])
            self.receipts.append(dict(receipt(), body=payload["body"]))
            raise TimeoutError()

        def update(repo, number, review_id, body):
            self.assertEqual((REPO, 9, 71), (repo, number, review_id))
            self.assertEqual(FLASH, body.splitlines()[0])
            self.assertIn("bill.py:1", body)
            self.assertIn("Bad value", body)
            self.assertNotIn("do-not-quote-secret", body)
            self.receipts[0]["body"] = body
            return self.receipts[0]

        self.client.create_review.side_effect = post
        self.client.update_review.side_effect = update
        self.engine.side_effect = [FlashUnavailable("network"), FlashUnavailable("network"), report()]
        self.assertEqual("reconciled", self.review())
        self.assertEqual("already-static", self.review())
        self.assertEqual("updated", self.review())
        self.assertEqual("already-reviewed", self.review())
        self.assertEqual(3, self.engine.call_count)
        self.client.create_review.assert_called_once()
        self.client.update_review.assert_called_once()

    def test_upgrade_requires_the_same_receipt_even_after_a_lost_response(self):
        old = [receipt()]
        self.client.list_reviews.side_effect = [old, old, old, [receipt(FLASH)]]
        self.client.update_review.side_effect = TimeoutError()
        self.assertEqual("reconciled", self.review())
        self.client.update_review.assert_called_once()
        self.client.create_review.assert_not_called()

    def test_upgrade_is_never_blindly_repeated_or_confirmed_by_another_id(self):
        old = [receipt()]
        self.client.list_reviews.side_effect = [old, old] + [[receipt(FLASH, 72)]] * 3
        self.client.update_review.side_effect = TimeoutError()
        with self.assertRaises(ReviewError):
            self.review()
        self.client.update_review.assert_called_once()
        self.client.create_review.assert_not_called()

    def test_concurrent_success_wins_even_if_our_model_was_unavailable(self):
        self.client.list_reviews.side_effect = [[receipt()], [receipt(FLASH)]]
        self.engine.side_effect = FlashUnavailable("network")
        self.assertEqual("already-reviewed", self.review())
        self.client.update_review.assert_not_called()
        self.client.create_review.assert_not_called()

    def test_version_is_rechecked_after_paginating_receipts(self):
        def paginate(*args):
            if self.client.list_reviews.call_count == 2:
                self.client.get_pull_request.return_value["head"]["sha"] = "d" * 40
            return [receipt()]

        self.client.list_reviews.side_effect = paginate
        self.assertEqual("stale", self.review())
        self.client.update_review.assert_not_called()
        self.client.create_review.assert_not_called()

    def test_post_cannot_be_confirmed_by_a_different_receipt(self):
        self.client.list_reviews.side_effect = [[], []] + [[receipt(FLASH, 72)]] * 3
        self.client.create_review.return_value = receipt(FLASH, 71)
        with self.assertRaises(ReviewError):
            self.review()
        self.client.create_review.assert_called_once()
        self.client.update_review.assert_not_called()

    def test_changed_or_ambiguous_static_receipt_blocks_writes(self):
        for current in ([], [receipt(review_id=72)], [receipt(), receipt(review_id=72)]):
            with self.subTest(current=current):
                self.client.list_reviews.side_effect = [[receipt()], current]
                with self.assertRaises(ReviewError):
                    self.review()
        self.client.update_review.assert_not_called()
        self.client.create_review.assert_not_called()

    def test_untrusted_marks_are_never_edit_targets(self):
        self.receipts.extend([
            dict(receipt(), user={"login": "github-actions[bot]", "id": 1}),
            dict(receipt(), user={"login": "someone", "id": 41898282}),
            dict(receipt(), commit_id="c" * 40),
            dict(receipt(), body="quoted\n" + STATIC),
            dict(receipt(), state="PENDING"),
        ])
        self.client.create_review.side_effect = lambda *args: self.receipts.append(receipt(FLASH, 73))
        self.assertEqual("published", self.review())
        self.client.create_review.assert_called_once()
        self.client.update_review.assert_not_called()

    def test_invalid_review_ids_fail_closed(self):
        for bad_id in (None, True, 0, -1, "71"):
            with self.subTest(review_id=bad_id), self.assertRaises(ReviewError):
                self.receipts[:] = [receipt(review_id=bad_id)]
                self.review()
        self.client.update_review.assert_not_called()
        self.client.create_review.assert_not_called()

    def test_client_updates_the_review_body_with_one_put(self):
        client = GitHubClient("fixture")
        with patch.object(client, "_request") as request:
            client.update_review(REPO, 9, 71, "body")
        request.assert_called_once_with("PUT", f"https://api.github.com/repos/{REPO}/pulls/9/reviews/71",
                                        {"body": "body"}, retry=False)
