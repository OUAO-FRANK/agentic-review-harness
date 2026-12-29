import io
import json
from pathlib import Path
import tempfile
import unittest

from diffledger.cli import main
from evoagent.service import ReviewService
from test_operations import local_settings

SHA = "a" * 40
DIFF = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old()\n+calculate()\n"


def sarif(sha=SHA, path="app.py", line=1, rule="ARG-CHECK"):
    return {"version": "2.1.0", "runs": [{
        "tool": {"driver": {"name": "typecheck"}},
        "versionControlProvenance": [{"revisionId": sha}],
        "results": [{"ruleId": rule, "level": "error", "message": {"text": "Argument needed"},
                     "locations": [{"physicalLocation": {"artifactLocation": {"uri": path},
                                                         "region": {"startLine": line}}}]}],
    }]}


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = ReviewService(local_settings(self.root, review_engine="local"))
        self.addCleanup(self.service.close)

    def test_import_is_bound_to_the_head_and_changed_file(self):
        for data in (sarif("b"*40), sarif(path="../app.py"), sarif(line=2), sarif(path="file:///app.py"),
                     sarif(path="else.py"), sarif(line=True), {"version": "2.1.0"}):
            with self.assertRaisesRegex(ValueError, "SARIF"):
                self.service.create_review("org/project", DIFF, base_sha="b"*40, head_sha=SHA, sarif=data)
        with self.assertRaisesRegex(ValueError, "SARIF"):
            self.service.enqueue_review("org/project", DIFF, sarif=sarif())

    def test_cli_and_durable_task_preserve_diagnostics_and_do_not_repeat_results(self):
        data = sarif()
        data["runs"] *= 2
        task_id = self.service.enqueue_review("org/project", DIFF, base_sha="b"*40, head_sha=SHA,
                                              sarif=data)["task_id"]
        # The in-memory queue starts delivery in submit(). Drain that worker before reading.
        self.service.queue.close(wait=True)
        self.assertEqual(self.service.store.dispatch.get(task_id)["attempts"], 1)
        report = self.service.store.get(task_id)["report"]
        item, = report["findings"]
        self.assertEqual(item["source"], "ci")
        self.assertEqual(item["evidence_refs"][0]["tool"], "typecheck")
        self.assertEqual(item["evidence_refs"][0]["sha"], SHA)
        source = self.root / "output.sarif"
        source.write_text(json.dumps(data))
        out = io.StringIO()
        self.assertEqual(main(["review", "--format", "json", "--detailed", "--sarif", str(source),
                               "--base-sha", "b"*40, "--head-sha", SHA], stdin=io.StringIO(DIFF), stdout=out), 0)
        self.assertEqual(json.loads(out.getvalue())["findings"], report["findings"])

    def test_same_cause_merges_provenance_while_distinct_causes_remain(self):
        from evoagent.review.diagnostics import apply_diagnostics, import_sarif
        from evoagent.models import Finding, ReviewReport, Severity
        report = ReviewReport("org/project", 4, "Summary", "medium", files_reviewed=["app.py"])
        report.findings = [Finding("ARG-CHECK", Severity.MEDIUM, "Check arguments", "Required argument",
                                   "app.py", 1, "calculate()", "Add argument", "Test", source="agent")]
        for rule in ("ARG-CHECK", "TYPE-CONVERSION"):
            apply_diagnostics(report, import_sarif(sarif(rule=rule), SHA, DIFF))
        self.assertEqual(len(report.findings), 2)
        same = next(f for f in report.findings if f.rule_id == "ARG-CHECK")
        self.assertEqual(same.gate["sources"], ["agent", "ci"])
        self.assertEqual(same.evidence_refs[-1]["tool"], "typecheck")
