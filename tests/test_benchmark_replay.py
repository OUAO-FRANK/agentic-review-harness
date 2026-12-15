import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BenchmarkReplayTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dataset = folder / "fixture.jsonl"
        corpus = ROOT / "evaluation_data" / "pr_diff_100.jsonl"
        with corpus.open(encoding="utf-8") as source:
            self.dataset.write_text(next(source), encoding="utf-8")
        self.reference = folder / "reference.json"
        self.output = folder / "replay.json"
        prepared = self.run_benchmark(self.reference)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        self.artifact = json.loads(self.reference.read_text(encoding="utf-8"))

    def run_benchmark(self, output, *arguments):
        return subprocess.run(
            [sys.executable, "-m", "scripts.run_real_pr_benchmark", str(self.dataset),
             "--offline-fixture", "--bootstrap-iterations", "10", "--output", str(output),
             *map(str, arguments)], cwd=ROOT, encoding="utf-8", capture_output=True, check=False,
        )

    def verify_reference(self, *arguments):
        self.reference.write_text(json.dumps(self.artifact), encoding="utf-8")
        return self.run_benchmark(self.output, "--verify-results", self.reference, *arguments)

    def test_replay_accepts_different_observed_timings(self):
        report = self.artifact["report"]
        report["duration_seconds"] = 12345
        report["case_results"][0]["latency_ms"] = 12345
        metrics = report["metrics"]
        split_metrics = report["by_split"][report["case_results"][0]["split"]]
        for measurements in (metrics, split_metrics):
            measurements["latency_ms"] = 12345
            measurements["average_latency_ms_per_pr"] = 12345

        replay = self.verify_reference()

        self.assertEqual(0, replay.returncode, replay.stderr)
        saved = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertNotEqual(12345, saved["report"]["duration_seconds"])

    def test_replay_rejects_changed_case_scores_before_overwriting_output(self):
        self.artifact["report"]["case_results"][0]["fp"] += 1
        self.output.write_text("existing result", encoding="utf-8")

        replay = self.verify_reference()

        self.assertEqual(2, replay.returncode)
        self.assertIn("benchmark results do not match", replay.stderr)
        self.assertEqual("existing result", self.output.read_text(encoding="utf-8"))
        manifest_only = self.run_benchmark(self.output, "--verify-manifest", self.reference)
        self.assertEqual(0, manifest_only.returncode, manifest_only.stderr)

    def test_replay_rejects_changed_confidence_intervals(self):
        self.artifact["pr_bootstrap_ci95"]["f1"] = [0.2, 0.4]

        replay = self.verify_reference()

        self.assertEqual(2, replay.returncode)
        self.assertIn("benchmark results do not match", replay.stderr)
        self.assertFalse(self.output.exists())

    def test_replay_rejects_a_different_run_identity(self):
        replay = self.verify_reference("--seed", "5")

        self.assertEqual(2, replay.returncode)
        self.assertIn("benchmark inputs do not match", replay.stderr)
        self.assertFalse(self.output.exists())

    def test_replay_rejects_a_malformed_prior_report(self):
        self.artifact["report"] = []

        replay = self.verify_reference()

        self.assertEqual(2, replay.returncode)
        self.assertIn("prior report has invalid benchmark results", replay.stderr)
        self.assertFalse(self.output.exists())
