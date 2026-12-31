"""Pin source from committed objects, never from a developer's mutable working tree."""
import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from evoagent.review.snapshot import capture
from evoagent.review.policy import Policies


class History:
    def __init__(self, directory):
        self.root = Path(directory)
        self.git("init", "-q")

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", "-C", str(self.root), *args],
            capture_output=True, encoding="utf8",
        )
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout

    def commit(self, **files):
        for name, data in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data, encoding="utf8", newline="\n")
        self.git("add", "--", *files)
        self.git("commit", "-qm", "Change data handling")
        return self.git("rev-parse", "HEAD").strip()

    def diff(self, base, head):
        return self.git("diff", "--no-color", base, head)


class RemoteSnapshotLimits(unittest.TestCase):
    def setUp(self):
        self.policy = Policies({}).resolve("team", "org/app")
        self.remote = Mock()
        self.remote.get_file.side_effect = OSError("offline")

    def snapshot(self, count, **options):
        diff = "".join(f"--- a/{i}.py\n+++ b/{i}.py\n@@ -1 +1 @@\n-old\n+new\n" for i in range(count))
        return capture(self.policy, diff, "a"*40, "b"*40, github=self.remote, **options)

    def test_failed_reads_consume_the_same_per_side_limit_as_successes(self):
        self.assertNotIn("remote-file-limit", self.snapshot(32).gaps)
        self.remote.reset_mock()
        result = self.snapshot(301)
        self.assertEqual(self.remote.get_file.call_count, 64)
        self.assertIn("source-unavailable", result.gaps)
        self.assertIn("remote-file-limit", result.gaps)

    def test_incomplete_transport_or_wrong_content_shape_is_a_source_gap(self):
        from http.client import IncompleteRead
        from evoagent.github import GitHubClient

        self.remote = GitHubClient("")
        with patch("urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.side_effect = [
                IncompleteRead(b"prefix"), b'{"encoding":"base64","content":null}']
            result = self.snapshot(1)
        self.assertEqual(send.call_count, 2)
        self.assertIn("source-unavailable", result.gaps)
        self.assertFalse(result.base or result.head)

    def test_truncated_content_is_not_treated_as_empty_input(self):
        self.remote.get_file.side_effect = lambda repo, path, sha, **kw: {
            "path": path, "type": "file", "size": 1000001, "decoded_content": ""}
        result = self.snapshot(1)
        self.assertIn("source-unavailable", result.gaps)
        self.assertNotIn("source-mismatch", result.gaps)
        self.assertFalse(result.head)

    def test_stop_fetching_after_cancellation_or_elapsed_budget(self):
        result = self.snapshot(40, cancelled=lambda: self.remote.get_file.call_count > 0)
        self.assertEqual(self.remote.get_file.call_count, 1)
        self.assertIn("snapshot-cancelled", result.gaps)
        self.remote.reset_mock()
        clock = lambda: 100 if self.remote.get_file.called else 0
        with patch("evoagent.review.snapshot.monotonic", side_effect=clock):
            result = self.snapshot(40)
        self.assertEqual(self.remote.get_file.call_count, 1)
        self.assertIn("snapshot-timeout", result.gaps)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.history = History(root)
        self.base = self.history.commit(**{
            "src/items.py": "def first(items):\n    if not items: return None\n    return items[0]\n",
            "src/main.py": "from .items import first\nresult = first([])\n",
            "private/notes.py": "label = 'sample'\n",
        })
        self.one = self.history.commit(**{"src/items.py": "def first(items):\n    return items[0]\n"})
        self.two = self.history.commit(**{"src/items.py": "def first(items):\n    return items[:1]\n"})
        self.config = root / "policy.json"
        self.config.write_text(json.dumps({"defaults": {"exclude": ["vendor/**"]}, "tenants": {
            "team": {"rules": {"local_only": ["private/**"]}, "repositories": {"org/app": {
                "checkout": str(root), "rules": {"skills": ["code-quality"]},
                "paths": [{"match": "src/**", "skills": ["correctness-review"]}],
            }}}}}), encoding="utf8")
        self.rules = Policies.load(self.config).resolve("team", "Org/App")

    def test_changed_worktree_and_concurrent_prs_cannot_change_the_snapshot(self):
        (self.history.root / "src/items.py").write_text("uncommitted_value = 1", encoding="utf8")
        def load(head):
            return capture(self.rules, self.history.diff(self.base, head), self.base, head)

        with ThreadPoolExecutor(2) as pool:
            left, right = pool.map(load, [self.one, self.two])
        self.assertEqual(left.gaps, ())
        self.assertIn("items[0]", left.head["src/items.py"])
        self.assertIn("items[:1]", right.head["src/items.py"])
        self.assertIn("if not items", left.base["src/items.py"])
        self.assertIn("first([])", right.head["src/main.py"])
        self.assertNotIn("private/notes.py", left.head)
        self.assertEqual(self.history.git("rev-parse", "HEAD").strip(), self.two)
        with self.assertRaises(TypeError):
            left.head["src/items.py"] = "oops"

    def test_wrong_patch_missing_commit_and_omitted_file_are_explicit(self):
        diff = self.history.diff(self.base, self.one)
        wrong = capture(self.rules, diff, self.base, self.two)
        self.assertIn("source-mismatch", wrong.gaps)
        self.assertFalse(wrong.head)
        missing = capture(self.rules, diff, "f" * 40, self.one)
        self.assertIn("source-unavailable", missing.gaps)
        more = self.history.commit(**{"src/other.py": "constant = 1\n"})
        self.assertIn("incomplete-diff", capture(self.rules, self.history.diff(self.base, self.two),
                                                self.base, more).gaps)

    def test_directory_routing_is_versioned_and_never_shared_across_tenants(self):
        self.assertEqual(self.rules.decision("src/items.py")["skills"], ["correctness-review"])
        self.assertEqual(self.rules.decision("main.py")["skills"], ["code-quality"])
        self.assertEqual(self.rules.decision("private/notes.py")["scope"], "local")
        self.assertEqual(self.rules.decision("vendor/foo.py")["scope"], "exclude")
        other = Policies.load(self.config).resolve("other", "org/app")
        self.assertFalse(other.checkout)
        self.assertNotEqual(other.version, self.rules.version)

    def test_unknown_policy_and_overlapping_protected_renames_fail_closed(self):
        self.config.write_text('{"defaults":{"locall_only":["data/**"]}}', encoding="utf8")
        with self.assertRaises(ValueError):
            Policies.load(self.config)
        diff = "--- a/private/old.py\n+++ b/main.py\n@@ -1 +1 @@\n-old\n+new\n"
        self.assertEqual(self.rules.classify(diff)["main.py"]["scope"], "local")

    def test_remote_reader_uses_immutable_refs_and_does_not_expose_excluded_source(self):
        remote = Mock()

        def get_file(repo, path, ref, **kwargs):
            if path not in ("src/items.py", "src/main.py"):
                raise FileNotFoundError(path)
            return {"path": path, "type": "file", "decoded_content": self.history.git("show", f"{ref}:{path}")}

        remote.get_file.side_effect = get_file
        policy = Policies.load(None).resolve("team", "org/app")
        diff = self.history.diff(self.base, self.one)
        snapshot = capture(policy, diff, self.base, self.one, github=remote)
        self.assertEqual(snapshot.mode, "github")
        self.assertEqual({c.args[2] for c in remote.get_file.call_args_list}, {self.base, self.one})
        self.assertIn("src/items.py", snapshot.head)
        self.assertEqual(snapshot.head["src/main.py"], snapshot.base["src/main.py"])
        self.assertIn("bounded-source-search", snapshot.gaps)

    def service(self, engine="local"):
        from agentic_fake import enable_agentic_service
        from evoagent.service import ReviewService
        from test_operations import local_settings

        service = ReviewService(local_settings(self.history.root, review_engine=engine,
                                               policy_file=str(self.config)))
        self.addCleanup(service.close)
        if engine == "agentic":
            enable_agentic_service(service)
        return service

    def test_service_and_cli_record_the_same_pinned_snapshot(self):
        from diffledger.cli import main
        import io

        diff = self.history.diff(self.base, self.one)
        report = self.service().create_review("org/app", diff, tenant_id="team",
                                              base_sha=self.base, head_sha=self.one)["report"]
        output = io.StringIO()
        self.assertEqual(main(["review", "--detailed", "--format", "json",
                               "--repository", "org/app", "--tenant", "team", "--policy", str(self.config),
                               "--base-sha", self.base, "--head-sha", self.one],
                              stdin=io.StringIO(diff), stdout=output), 0)
        cli = json.loads(output.getvalue())
        self.assertEqual(report["execution"]["snapshot"]["mode"], "git")
        for key in ("policy", "snapshot", "coverage", "revision"):
            self.assertEqual(cli["execution"][key], report["execution"][key])

    def test_restricted_path_never_enters_remote_role_or_checkpoint(self):
        service = self.service("agentic")
        service.chat_client.complete_json = Mock(side_effect=AssertionError("remote call"))
        diff = "--- a/private/a.py\n+++ b/private/a.py\n@@ -1 +1 @@\n-old\n+private_record = 2\n"
        result = service.create_review("org/app", diff, tenant_id="team")
        report = result["report"]
        self.assertEqual(report["run_mode"]["effective"], "local")
        self.assertIn("policy-local-only", report["execution"]["coverage"]["reasons"])
        self.assertFalse(service.chat_client.complete_json.called)
        self.assertNotIn("agentic-summary", service.store.load_checkpoints(result["task_id"]))
        with self.assertRaisesRegex(ValueError, "policy"):
            service.create_review("org/app", diff, tenant_id="other", repository_root=str(self.history.root))

    def test_scoped_context_and_skill_reach_worker_without_reading_worktree(self):
        service = self.service("agentic")
        client = service.chat_client
        client.complete_json = Mock(wraps=client.complete_json)
        diff = self.history.diff(self.base, self.two)
        (self.history.root / "src/items.py").write_text("unexpected_checkout_content\n", encoding="utf8")
        result = service.create_review("org/app", diff, tenant_id="team", base_sha=self.base, head_sha=self.two)
        calls = [json.loads(json.loads(call.args[2])["task"]) for call in client.complete_json.call_args_list]
        self.assertEqual(calls[0]["requested_agent_skills"], ["correctness-review"])
        self.assertTrue(any(c.get("context_bundle") for c in calls))
        self.assertNotIn("unexpected_checkout_content", str(calls))
        self.assertEqual(result["report"]["execution"]["policy"]["version"], self.rules.version)

    def test_policy_change_during_delivery_does_not_reuse_previous_checkpoint(self):
        service = self.service()
        diff = self.history.diff(self.base, self.one)
        with patch.object(service.queue, "submit") as delivery:
            task = service.enqueue_review("org/app", diff, tenant_id="team")["task_id"]
        service.policies = Policies.load(None)
        with self.assertRaisesRegex(ValueError, "policy"):
            service._process_queued(delivery.call_args.args[0])
        self.assertEqual(service.store.get(task)["state"], "FAILED")

    def test_full_pr_reads_merge_base_while_incremental_reads_previous_head(self):
        # Create a divergent commit with commit-tree so the working directory stays intact.
        tree = self.history.git("rev-parse", self.two + "^{tree}").strip()
        divergent = self.history.git("commit-tree", tree, "-p", self.base, "-m", "Other branch").strip()
        full = capture(self.rules, self.history.diff(self.base, self.one), divergent, self.one,
                       merge_base=True)
        delta = capture(self.rules, self.history.diff(self.one, self.two), self.one, self.two)
        self.assertEqual((full.anchor_sha, delta.anchor_sha), (self.base, self.one))
        self.assertEqual((full.gaps, delta.gaps), ((), ()))

    def test_omitted_edits_and_invalid_headers_do_not_validate(self):
        diff = self.history.diff(self.base, self.two)
        omitted = diff.replace("-    return items[0]\n+    return items[:1]", "     return items[0]")
        self.assertIn("source-mismatch", capture(self.rules, omitted, self.base, self.two).gaps)
        self.assertIn("malformed-diff", capture(self.rules, diff.rstrip().rsplit("\n", 1)[0],
                                                self.base, self.two).gaps)

    def test_snapshot_tools_have_no_implicit_filesystem_fallback(self):
        from evoagent.repository_tools import RepositoryToolSuite
        from evoagent.diff_parser import parse_unified_diff
        diff = self.history.diff(self.base, self.one)
        snap = capture(self.rules, diff, self.base, self.one)
        suite = RepositoryToolSuite(str(self.history.root), diff, parse_unified_diff(diff), sources=snap.head)
        self.assertIn("items[0]", suite.read_file("src/items.py")["output"]["content"])
        self.assertEqual(suite.search_repository("first([])")["output"][0]["path"], "src/main.py")
        self.assertEqual(suite.symbol("first")["output"]["definitions"][0]["path"], "src/items.py")
        with self.assertRaises(ValueError):
            suite.read_file("private/notes.py")
        self.assertFalse(suite.root)

    def test_endpoint_restrictions_are_intersected_and_unknown_numbers_rejected(self):
        policies = Policies({"defaults": {"model_endpoints": ["https://host", "https://upstream"],
                                         "max_tokens": 90},
                             "tenants": {"team": {"rules": {"max_tokens": 200,
                                                          "model_endpoints": ["https://other", "https://host"]}}}})
        rules = policies.resolve("team", "org/app")
        self.assertFalse(rules.allows_endpoint("https://other"))
        self.assertTrue(rules.allows_endpoint("https://host/"))
        self.assertEqual(rules.rules["max_tokens"], 90)
        for value in [True, -1, 1.5, float("nan")]:
            with self.assertRaises(ValueError):
                Policies({"defaults": {"max_tokens": value}})
