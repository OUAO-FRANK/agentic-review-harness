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

