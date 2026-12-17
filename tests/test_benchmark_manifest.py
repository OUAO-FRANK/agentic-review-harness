import unittest
from dataclasses import replace
from unittest.mock import Mock

from diffledger.evaluation.manifest import (
    BenchmarkManifest,
    bootstrap_intervals,
    validate_pinned_cases,
)
from scripts.import_github_pr_dataset import build_record

BASE = "a" * 40
HEAD = "b" * 40
DIFF = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+total = 1\n"
PUBLIC_PULL = {
    "base": {"sha": "c" * 40, "repo": {"private": False}},
    "head": {"sha": HEAD},
}


def case(**updates):
    return {
        "id": "org/repo#1", "repository": "org/repo", "pull_request": 1,
        "split": "holdout", "diff": DIFF, "expected_findings": [],
        "source": {
            "kind": "public-github-pr", "public_url": "https://github.com/org/repo/pull/1",
            "base_sha": BASE, "head_sha": HEAD, "label_reference": "reviewed-labels-v1",
        },
        **updates,
    }


class BenchmarkManifestTests(unittest.TestCase):
    def test_fingerprint_changes_with_dataset_and_configuration(self):
        manifest = BenchmarkManifest("dataset", "real-pr", "local", "implementation", 2, 200, 17)
        for change in ({"dataset_sha256": "other"}, {"bootstrap_seed": 18}, {"line_tolerance": 1}):
            self.assertNotEqual(manifest.fingerprint, replace(manifest, **change).fingerprint)
        self.assertEqual(manifest.fingerprint, replace(manifest).fingerprint)

    def test_real_pr_requires_pinned_revisions_and_label_reference(self):
        good = case()
        validate_pinned_cases([good])
        for key in ("base_sha", "head_sha", "label_reference"):
            bad = case(source={k: v for k, v in good["source"].items() if k != key})
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_pinned_cases([bad])
        with self.assertRaisesRegex(ValueError, "duplicates a PR"):
            validate_pinned_cases([good, case(id="duplicate-id")])
        another = case(
            id="same-repository", repository="ORG/REPO", pull_request=2, split="train",
            source={**good["source"], "public_url": "https://github.com/ORG/REPO/pull/2"},
        )
        with self.assertRaisesRegex(ValueError, "shares a repository across splits"):
            validate_pinned_cases([good, another])

    def test_bootstrap_is_seeded_and_uses_pr_results_as_units(self):
        cases = [{"tp": 2, "fp": 0, "fn": 0}, {"tp": 0, "fp": 2, "fn": 2}]
        report = bootstrap_intervals(cases, iterations=200, seed=17)
        self.assertEqual(report, bootstrap_intervals(cases, iterations=200, seed=17))
        self.assertEqual([0.0, 1.0], report["f1"])
        perfect = bootstrap_intervals([cases[0]], iterations=20, seed=17)
        self.assertEqual({"precision": [1.0, 1.0], "recall": [1.0, 1.0], "f1": [1.0, 1.0]}, perfect)

    def test_importer_reads_the_labelled_revision_range(self):
        remote = Mock()
        remote.get_pull_request.return_value = PUBLIC_PULL
        remote.compare_commits.return_value = {
            "status": "ahead", "merge_base_commit": {"sha": BASE},
            "files": [{"filename": "app.py", "additions": 1, "deletions": 1}],
        }
        remote.fetch_compare_diff.return_value = DIFF
        record = build_record({
            "repository": "org/repo", "pull_request": 1, "split": "holdout",
            "base_sha": BASE, "head_sha": HEAD, "label_reference": "reviewed-labels-v1",
            "expected_findings": [],
        }, remote)
        remote.get_pull_request.assert_called_once_with("org/repo", 1)
        remote.compare_commits.assert_called_once_with("org/repo", BASE, HEAD)
        remote.fetch_compare_diff.assert_called_once_with("org/repo", BASE, HEAD)
        self.assertEqual(BASE, record["source"]["base_sha"])
        self.assertEqual(HEAD, record["source"]["head_sha"])
        self.assertEqual(DIFF, record["diff"])

    def test_importer_rejects_an_unpinned_label_before_network_access(self):
        remote = Mock()
        with self.assertRaisesRegex(ValueError, "pinned SHAs"):
            build_record({
                "repository": "org/repo", "pull_request": 1, "split": "holdout",
                "expected_findings": [], "label_reference": "reviewed-labels-v1",
            }, remote)
        self.assertEqual([], remote.mock_calls)

    def test_importer_rejects_an_unverified_pull_request_before_fetching_its_diff(self):
        for pull, message in (
            ({**PUBLIC_PULL, "head": {"sha": "d" * 40}}, "does not match the labelled head"),
            ({**PUBLIC_PULL, "head": {}}, "does not match the labelled head"),
            ({**PUBLIC_PULL, "base": {"repo": {"private": True}}}, "requires a public repository"),
        ):
            with self.subTest(pull=pull):
                remote = Mock()
                remote.get_pull_request.return_value = pull
                remote.compare_commits.return_value = {
                    "status": "ahead", "merge_base_commit": {"sha": BASE},
                    "files": [{"filename": "app.py", "additions": 1, "deletions": 1}],
                }
                remote.fetch_compare_diff.return_value = DIFF
                with self.assertRaisesRegex(ValueError, message):
                    build_record({
                        "repository": "org/repo", "pull_request": 1, "split": "holdout",
                        "base_sha": BASE, "head_sha": HEAD, "label_reference": "reviewed-labels-v1",
                        "expected_findings": [],
                    }, remote)
                remote.compare_commits.assert_not_called()
                remote.fetch_compare_diff.assert_not_called()

    def test_importer_rejects_a_diff_for_the_wrong_file(self):
        remote = Mock()
        remote.get_pull_request.return_value = PUBLIC_PULL
        remote.compare_commits.return_value = {
            "status": "ahead", "merge_base_commit": {"sha": BASE},
            "files": [{"filename": "different.py", "additions": 1, "deletions": 1}],
        }
        remote.fetch_compare_diff.return_value = DIFF

        with self.assertRaisesRegex(ValueError, "incomplete comparison diff"):
            build_record({
                "repository": "org/repo", "pull_request": 1, "split": "holdout",
                "base_sha": BASE, "head_sha": HEAD, "label_reference": "reviewed-labels-v1",
                "expected_findings": [],
            }, remote)
