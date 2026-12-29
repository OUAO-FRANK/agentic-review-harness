"""Transport doubles exercise routing and evidence without running a model."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from evoagent.service import ReviewService
from test_operations import local_settings
from test_behavior import example, DIFF


class Responses:
    provider = "fixture"
    model = "fixture"

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def complete_json(self, role, system, user, ledger, max_tokens=None):
        self.calls.append((role, json.loads(user)))
        ledger.record_model(role, self.provider, self.model, {"prompt_tokens": 4, "completion_tokens": 1}, 1)
        reply = next(self.responses)
        if isinstance(reply, Exception):
            raise reply
        return reply


def service_for(test, root, client, **options):
    settings = local_settings(root, review_profile="evidence", **options)
    service = ReviewService(settings)
    test.addCleanup(service.close)
    service.chat_client = client
    service.reviewer = service._build_agentic_reviewer()
    service.harness.reviewer = service.reviewer
    return service


CHANGE = DIFF.replace("+1,2", "+1,3").replace("     return items[0]", "+    # now assume nonempty\n     return items[0]")
CANDIDATE = {"title": "Unexpected empty input", "rule_id": "FIRST", "symbol": "first",
             "path": "app/items.py", "line": 2, "failure": "IndexError", "caller_path": "app/main.py",
             "caller_line": 2, "evidence": "# now assume nonempty"}


class DirectReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def run_review(self, *answers):
        client = Responses(*answers)
        service = service_for(self, self.root, client)
        snapshot = example(new="def first(items):\n    # now assume nonempty\n    return items[0]\n")
        with patch("evoagent.review.workspace.capture", return_value=snapshot):
            report = service.create_review("team/app", CHANGE, 1, base_sha="a"*40, head_sha="b"*40)["report"]
        return client, report

    def test_one_direct_pass_no_critic_and_one_corroborated_finding(self):
        client, report = self.run_review({"findings": [CANDIDATE, CANDIDATE]})
        self.assertEqual([c[0] for c in client.calls], ["direct"])
        self.assertEqual(report["execution"]["llm_calls"], 1)
        self.assertEqual(report["execution"]["profile"], "evidence")
        self.assertEqual(len(report["findings"]), 1)
        self.assertEqual(report["findings"][0]["gate"]["sources"], ["behavior", "direct"])
        self.assertEqual(report["execution"]["candidates"][0]["status"], "confirmed")
        self.assertIn("first", str(report["execution"]["behavior"]["queries"]))

    def test_incomplete_claim_is_completed_at_most_once_and_never_silently_lost(self):
        incomplete = {key: value for key, value in CANDIDATE.items() if key != "caller_line"}
        client, report = self.run_review({"findings": [incomplete]}, {"findings": []})
        self.assertEqual([c[0] for c in client.calls], ["direct", "clarify"])
        self.assertEqual(len(report["findings"]), 1)
        candidate, = report["execution"]["candidates"]
        self.assertEqual(candidate["status"], "needs-review")
        self.assertEqual(candidate["raw"], incomplete)
        self.assertIn("caller_line", candidate["missing"])
        self.assertEqual(report["execution"]["coverage"]["status"], "partial")

    def test_wrong_consumer_cannot_approve_and_structured_repair_cannot_rewrite_claim(self):
        incomplete = dict(CANDIDATE, caller_line=None)
        _, report = self.run_review({"findings": [incomplete]},
                                    {"findings": [dict(CANDIDATE, path="app/unrelated.py")]})
        self.assertEqual(report["execution"]["candidates"][0]["status"], "needs-review")
        self.assertEqual(report["findings"][0]["gate"].get("sources", ["behavior"]), ["behavior"])

    def test_one_partial_pass_keeps_original_and_repaired_data(self):
        incomplete = dict(CANDIDATE, caller_line=None)
        client, report = self.run_review({"findings": [incomplete]}, {"findings": [CANDIDATE]})
        candidate, = report["execution"]["candidates"]
        self.assertEqual(candidate["status"], "confirmed")
        self.assertEqual(candidate["raw"], incomplete)
        self.assertEqual(candidate["resolved"], CANDIDATE)
        self.assertEqual(len(client.calls), 2)
