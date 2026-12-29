import hashlib
import hmac
import unittest
from unittest.mock import patch

from evoagent.github import GitHubClient, verify_signature


class GitHubSignatureTests(unittest.TestCase):
    def test_signature_verification(self):
        body = b'{"ok":true}'
        signature = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        self.assertTrue(verify_signature("secret", body, signature))
        self.assertFalse(verify_signature("wrong", body, signature))


class GitHubReviewTests(unittest.TestCase):
    def test_snapshot_reads_respect_remaining_budget_and_do_not_retry(self):
        client = GitHubClient("")
        with (patch("evoagent.github.time.monotonic", return_value=100),
              patch("urllib.request.urlopen", side_effect=TimeoutError) as send):
            with self.assertRaises(RuntimeError):
                client.get_file("org/repo", "a.py", "a"*40, deadline=103)
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["timeout"], 3)
            with self.assertRaises(TimeoutError):
                client.compare_commits("org/repo", "a"*40, "b"*40, deadline=98)
            send.assert_called_once()

    def test_snapshot_transport_rejects_oversized_response_before_decoding(self):
        client = GitHubClient("")
        with patch("urllib.request.urlopen") as send:
            stream = send.return_value.__enter__.return_value
            stream.read.side_effect = lambda size: b"x" * size
            with self.assertRaisesRegex(ValueError, "response too large"):
                client.get_file("org/repo", "big.txt", "a"*40)
        self.assertLess(stream.read.call_args.args[0], 1024*1024)

    def test_review_post_is_attempted_once_on_timeout(self):
        client = GitHubClient("test-token")
        with patch("urllib.request.urlopen", side_effect=TimeoutError) as send:
            with self.assertRaises(RuntimeError):
                client.create_review("org/repo", 7, {"event": "COMMENT", "body": "Review"})
        send.assert_called_once()

    def test_lists_comments_beyond_the_first_page(self):
        client = GitHubClient("test-token")
        first_page = [{"id": n} for n in range(100)]
        with patch.object(client, "_json", side_effect=[first_page, [{"id": 100}]]) as request:
            comments = client.list_review_comments("org/repo", 7)
        self.assertEqual(list(range(101)), [item["id"] for item in comments])
        self.assertTrue(request.call_args.args[1].endswith("&page=2"))


if __name__ == "__main__":
    unittest.main()

