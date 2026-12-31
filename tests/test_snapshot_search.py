"""Offline GitHub Contents probes with two independently pinned revisions."""
import base64
from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from evoagent.github import GitHubClient
from evoagent.review.behavior import inspect_change
from evoagent.review.policy import Policies
from evoagent.review.snapshot import capture

BASE, HEAD = "a" * 40, "b" * 40
MODULE = "app/items.py"
BEFORE = "def first(items):\n    if not items: return None\n    return items[0]\n"
AFTER = "def first(items):\n    return items[0]\n"
DIFF = ("--- a/app/items.py\n+++ b/app/items.py\n@@ -1,3 +1,2 @@\n def first(items):\n"
        "-    if not items: return None\n     return items[0]\n")
CALLER = "from .items import first\nresult = first([])\n"


class RemoteSearchTests(unittest.TestCase):
    def setUp(self):
        self.files = {BASE: {MODULE: BEFORE}, HEAD: {MODULE: AFTER}}
        self.remote = Mock(spec=["get_file"])
        self.remote.get_file.side_effect = self.read
        self.requests = []

    def read(self, repo, path, sha, *, deadline):
        self.assertEqual(repo, "org/app")
        self.requests.append((path, sha, deadline))
        if path not in self.files[sha]:
            raise FileNotFoundError(path)
        return {"type": "file", "path": path, "decoded_content": self.files[sha][path]}

    def capture(self, *, diff=DIFF, cancelled=None, **rules):
        policy = Policies({"defaults": rules}).resolve("team", "org/app")
        return capture(policy, diff, BASE, HEAD, github=self.remote, cancelled=cancelled)

    def test_unchanged_caller_and_test_are_independent_witnesses(self):
        for files in self.files.values():
            files["app/main.py"] = CALLER
            files["tests/test_items.py"] = "from app.items import first\nassert first([]) == None\n"
            files["app/test_items.py"] = "from .other import first\nassert first([]) == None\n"
        snapshot = self.capture()
        self.assertEqual(set(snapshot.head), {MODULE, "app/main.py", "tests/test_items.py"})
        self.assertEqual(set(snapshot.base), set(snapshot.head))
        self.assertNotIn("changed-files-only", snapshot.gaps)
        self.assertNotIn("source-unavailable", snapshot.gaps)
        self.assertEqual(len({row[2] for row in self.requests}), 1)
        self.assertEqual(len(set(self.requests)), len(self.requests))
        decisions = inspect_change(snapshot, DIFF)["decisions"]
        self.assertEqual({d["witness"]["caller"]["path"] for d in decisions if d["status"] == "confirmed"},
                         {"app/main.py", "tests/test_items.py"})

    def test_direct_import_is_read_without_following_transitive_or_restricted_paths(self):
        imports = "from .helpers import normalize\nfrom .private import secret\nfrom . import helpers\n"
        for files in self.files.values():
            files[MODULE] = imports + files[MODULE]
            files["app/helpers.py"] = "from .deeper import other\nraise RuntimeError('never execute')\n"
            files["app/private.py"] = "sensitive = 1\n"
        result = self.capture(diff=DIFF.replace("-1,3 +1,2", "-4,3 +4,2"),
                              local_only=["app/private.py"], exclude=["tests/**", "app/tests/**"])
        self.assertIn("app/helpers.py", result.head)
        self.assertIn("app/helpers.py", result.base)
        self.assertFalse(any("deeper" in path or "private" in path or "tests/" in path
                             for path, _, _ in self.requests))
        self.assertEqual(len(set(self.requests)), len(self.requests))

    def test_missing_baseline_cannot_prove_a_regression(self):
        self.files[HEAD]["app/main.py"] = CALLER
        snapshot = self.capture()
        self.assertIn("app/main.py", snapshot.head)
        self.assertNotIn("app/main.py", snapshot.base)
        self.assertFalse(inspect_change(snapshot, DIFF)["decisions"])

    def test_one_wrapper_is_linked_within_the_same_probe_budget(self):
        for files in self.files.values():
            files["app/main.py"] = "from .service import load\nresult = load([])\n"
            files["app/service.py"] = "from .items import first\ndef load(xs): return first(xs)\n"
            files["app/caller.py"] = "from .other import load\nload([])\n"
        snapshot = self.capture()
        self.assertEqual(set(snapshot.head), {MODULE, "app/main.py", "app/service.py"})
        self.assertEqual(set(snapshot.base), set(snapshot.head))
        self.assertLessEqual(sum(sha == HEAD for _, sha, _ in self.requests), 9)
        decision, = inspect_change(snapshot, DIFF)["decisions"]
        self.assertEqual(decision["status"], "confirmed")
        self.assertEqual(decision["witness"]["caller"]["path"], "app/main.py")
        self.assertEqual(decision["witness"]["via"][0]["path"], "app/service.py")

    def test_two_modules_share_the_probe_budget(self):
        other = "shop/price.py"
        self.files[BASE][other] = BEFORE
        self.files[HEAD][other] = AFTER
        for files in self.files.values():
            files["tests/test_items.py"] = "from app.items import first\nfirst([])\n"
            files["tests/test_price.py"] = "from shop.price import first\nfirst([])\n"
        snapshot = self.capture(diff=DIFF + DIFF.replace(MODULE, other), max_queries=8)
        self.assertIn("tests/test_items.py", snapshot.base)
        self.assertIn("tests/test_price.py", snapshot.head)
        self.assertLessEqual(len(self.requests), 4 + 8)

    def test_real_client_treats_optional_404_as_absence_and_stops_on_rate_limit(self):
        self.remote = GitHubClient("")

        def response(text):
            encoded = base64.b64encode(text.encode()).decode()
            file = dict(type="file", path=MODULE, content=encoded, encoding="base64")
            return BytesIO(json.dumps(file).encode())

        with patch("urllib.request.urlopen", side_effect=[
            response(BEFORE), response(AFTER),
            HTTPError("offline", 404, "missing", {}, None),
            HTTPError("offline", 429, "stop", {}, None),
        ]) as send:
            result = self.capture()
        self.assertEqual(send.call_count, 4)
        self.assertEqual(result.head[MODULE], AFTER)
        self.assertIn("context-unavailable", result.gaps)
        self.assertNotIn("source-unavailable", result.gaps)

    def test_renamed_restricted_path_is_not_a_seed_or_candidate(self):
        diff = DIFF.replace("a/app/items.py", "a/private/old.py")
        self.capture(diff=diff, local_only=["private/**"])
        self.assertFalse(self.requests)

    def test_context_reads_share_the_byte_budget_and_stop_mid_search(self):
        for files in self.files.values():
            files["app/main.py"] = CALLER
        with patch("evoagent.review.snapshot._MAX_TOTAL", len(BEFORE.encode())):
            result = self.capture()
        self.assertIn("snapshot-limit", result.gaps)
        self.assertEqual(set(result.head), {MODULE})
        self.requests.clear()
        result = self.capture(cancelled=lambda: len(self.requests) >= 3)
        self.assertEqual(len(self.requests), 3)
        self.assertIn("snapshot-cancelled", result.gaps)
        self.assertNotIn("app/main.py", result.base)
        self.assertFalse(inspect_change(result, DIFF)["decisions"])

    def test_original_limits_and_cancellation_cover_optional_reads(self):
        with patch("evoagent.review.snapshot._REMOTE_FILES", 2):
            snapshot = self.capture()
        self.assertEqual(sum(sha == HEAD for _, sha, _ in self.requests), 2)
        self.assertIn("remote-file-limit", snapshot.gaps)
        self.requests.clear()
        snapshot = self.capture(cancelled=lambda: len(self.requests) >= 2)
        self.assertEqual(len(self.requests), 2)
        self.assertIn("snapshot-cancelled", snapshot.gaps)
        self.requests.clear()
        with patch("evoagent.review.snapshot.monotonic", side_effect=lambda: 100 if len(self.requests) >= 2 else 0):
            snapshot = self.capture()
        self.assertEqual(len(self.requests), 2)
        self.assertIn("snapshot-timeout", snapshot.gaps)
        self.requests.clear()
        self.capture(max_queries=0)
        self.assertEqual(len(self.requests), 2)

    def test_no_expansion_without_a_valid_allowed_change(self):
        self.capture(exclude=["app/*"])
        self.assertFalse(self.requests)
        mismatch = self.capture(diff=DIFF.replace("items[0]", "items[1]"))
        self.assertIn("source-mismatch", mismatch.gaps)
        self.assertEqual(len(self.requests), 2)
        policy = Policies({}).resolve("team", "org/app")
        self.assertEqual(capture(policy, DIFF, BASE, HEAD).gaps, ("diff-only",))
