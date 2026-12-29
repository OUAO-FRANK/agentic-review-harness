"""Check the evidence that actually reaches discovery and the final decision."""

import json
from unittest import TestCase
from unittest.mock import Mock, patch

from evoagent.review.behavior import snapshot
from evoagent.review.flow import build_flow
from evoagent.review.recall import review_contracts


def review(file, lines, *replies, extra=None):
    flow = build_flow({file: "\n".join(lines), **(extra or {})})
    client = Mock()
    client.complete_json.side_effect = replies
    diff = f"--- a/{file}\n+++ b/{file}\n@@ -0,0 +1,{len(lines)} @@\n"
    with patch("evoagent.review.behavior.snapshot", return_value=flow):
        found, trace = review_contracts(diff + "".join(f"+{s}\n" for s in lines), client, None, behavioral=True)
    return found, trace, [c.args[2] for c in client.complete_json.call_args_list]


def decision(source, quote, **changes):
    row = dict(index=0, verdict="supported", introduced=True, reachable=True, violated=True,
               source=source, quote=quote, actual="empty prefix", expected="original input",
               reason="Loses the label")
    return {"decisions": [dict(row, **changes)]}


class ExecutionEvidenceTests(TestCase):
    def test_json_fixture_reaches_a_caller_after_a_truth_check_but_not_a_type_check(self):
        lines = ["import json", "def load(path):", "    try:",
                 "        record = json.loads(path.read_text())", "    except ValueError:", "        return {}",
                 "    if 'error' in record:", "        return {}", "    return record", "def show(path):",
                 "    item = load(path)", "    if not item:", "        return 0", "    return item.get('x')"]
        _, trace, calls = review("reader.py", lines, {"findings": []}, {"decisions": []})
        self.assertEqual([d["origin"] for d in trace["drafts"]], ["json_shape"])
        self.assertIn("item.get", calls[1])
        lines[11] = "    if not isinstance(item, dict):"
        _, trace, _ = review("reader.py", lines, {"findings": []})
        self.assertFalse(trace["drafts"])

    def test_argument_binding_and_return_reach_both_stages(self):
        claim = dict(anchor="A4", title="Missing value", trigger="factor is zero",
                     effect="adding one to None", test="expect a number")
        lines = ["from lib import scale", "def show(raw, factor):",
                 "    value = scale(raw, rate=factor)", "    return value + 1"]
        _, _, calls = review("view.py", lines, {"findings": [claim]}, {"decisions": []},
                             extra={"lib.py": "def scale(amount, rate):\n    if not rate:\n"
                                              "        return None\n    return amount * rate"})
        self.assertIn("factor -> rate", calls[0])
        batch = json.loads(calls[1])
        claim = batch["proposals"][0]
        self.assertIn("lib.py:3 return None", claim["execution_paths"])
        self.assertIn(["lib.py", 3, "return None"], [batch["sources"][k] for k in claim["check_sources"]])

    def test_changed_large_source_survives_but_unchanged_file_does_not(self):
        with patch("evoagent.review.behavior.subprocess.check_output",
                   return_value=b"100644 blob\tlarge.rs\0" b"100644 blob\tother.rs\0"), \
                patch("evoagent.review.behavior.Path.stat", return_value=Mock(st_size=456623)), \
                patch("evoagent.review.behavior.read_repository_source", return_value=" " * 456623):
            flow = snapshot(".", ["large.rs"], [{"path": "other.rs"}])
        self.assertEqual(list(flow.lines), ["large.rs"])

    def test_narrowing_is_proposed_and_self_citation_has_one_independent_replay(self):
        lines = ["fn select(raw: u64) -> u8 {", "    let idx = raw as u8;",
                 "    if idx >= 8 { return 255; }", "    idx", "}"]
        good = decision("A3", lines[2].strip(), actual="select(256) returns zero",
                        expected="invalid value returns 255", reason="The bound sees zero")
        found, trace, calls = review("index.rs", lines, {"findings": []}, decision("A2", lines[1].strip()), good)
        self.assertEqual([d["origin"] for d in trace["drafts"]], ["narrowing"])
        self.assertIn("raw=256", calls[0])
        self.assertEqual(len(calls), 3)
        self.assertIn("raw=256", calls[2])
        self.assertEqual(trace["decisions"][0]["prior"]["reason"], "Proposal cited itself")
        self.assertEqual(len(found), 1)

    def test_split_preserves_the_input_even_when_the_model_claims_truncation(self):
        lines = ["def normalize(label):", "    if ' (' in label:",
                 "        label = label.split(' (')[0]", "    return label"]
        claim = dict(anchor="A3", title="Truncates name", trigger="format `load(test)`",
                     effect="truncated at the parenthesis", test="expect full name")
        vote = decision("A2", lines[1].strip())
        found, trace, calls = review("label.py", lines, {"findings": [claim]}, vote)
        self.assertFalse(found)
        self.assertEqual(trace["decisions"][0]["verdict"], "unproven")
        self.assertIn("preserves", trace["decisions"][0]["reason"])
        self.assertIn("load(test)", calls[1])

    def test_branch_evidence_can_refute_a_supported_claim_without_creating_one(self):
        lines = ["if preview; then", "  echo preview", "elif confirm; then", "  backup file", "fi"]
        claim = dict(anchor="A4", title="Backup on decline", trigger="decline",
                     effect="backup runs", test="count calls")
        agree = decision("A3", "elif confirm; then", actual="runs", expected="skipped")
        disagree = decision("A3", "elif confirm; then", verdict="contradicted", reachable=False,
                            actual="skipped", expected="skipped", reason="Only runs when confirmed")
        found, trace, calls = review("save.sh", lines, {"findings": [claim]}, agree, disagree)
        self.assertEqual(len(trace["drafts"]), 1)
        self.assertIn("confirm=true", calls[1])
        self.assertFalse(found)
        self.assertEqual(trace["decisions"][0]["prior"]["verdict"], "supported")
        self.assertEqual(trace["decisions"][0]["verdict"], "contradicted")
