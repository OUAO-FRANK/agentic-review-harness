import hashlib
import unittest
from unittest.mock import patch

from evoagent.review.flow import build_flow
from scripts import replay_behavior as replay


DIFF = "--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,3 @@\n+a = 1\n+b = 2\n+f(a, b)\n"
CASE = {
    "id": "toy",
    "diff": DIFF,
    "source": {"label_indices": [4, 10]},
    "expected_findings": [
        {"path": "a.py", "start_line": 1, "end_line": 1},
        {"path": "a.py", "start_line": 2, "end_line": 3},
    ],
}


class HistoricalRoutingTests(unittest.TestCase):
    def test_visible_evidence_does_not_count_as_a_challenge_proposal(self):
        requests = ["A1 +a = 1\nA1 allocation evidence [2]: observed"]
        with patch.dict(replay.HISTORY, {"toy": {4: (1, "allocation")}}):
            result = replay.score(CASE, requests, [])
        summary = replay.summarize([result])
        self.assertEqual(summary["path_evidence"], 1)
        self.assertEqual(summary["challenge_proposed"], 0)
        self.assertEqual(summary["challenge_sourced"], 0)

    def test_empty_replies_route_local_claim_with_evidence_without_publishing(self):
        lines = ["let labels = days.map { day in", "    let s = DateFormatter().string(from: day.date)", "}"]
        diff = "--- a/day.swift\n+++ b/day.swift\n@@ -0,0 +1,3 @@\n" + "".join(f"+{line}\n" for line in lines)
        flow = build_flow({"day.swift": "\n".join(lines)})
        with patch("evoagent.review.behavior.snapshot", return_value=flow), \
                patch("evoagent.review.recall.review_context", return_value=[]):
            captured = replay.capture(replay.INDEX.parent, "toy", {"base": "a"*40, "head": "b"*40},
                                      hashlib.sha256(diff.encode()).hexdigest(), raw=diff.encode())
        patch_text, requests, challenges, published = captured
        case = dict(id="toy", diff=patch_text, source={"label_indices": [4]},
                    expected_findings=[dict(path="day.swift", start_line=1, end_line=3)])
        with patch.dict(replay.HISTORY, {"toy": {4: (2, "allocation")}}):
            result = replay.score(case, requests, [], challenges=challenges, published=published)
        summary = replay.summarize([result])
        self.assertEqual(summary["challenge_proposed"], 1)
        self.assertEqual(summary["challenge_sourced"], 1)
        self.assertEqual(summary["published_with_empty_votes"], 0)

    def test_sources_are_scoped_to_the_matching_proposal_and_batch(self):
        claim = dict(path="a.py", line=1, evidence="a = 1", path_checks=[{"kind": "allocation"}],
                     check_sources=["A2"])
        other = dict(claim, path="b.py", check_sources=["A3"])
        sources = {"A3": ["b.py", 2, "use(b)"]}
        second = dict(proposals=[other], sources={"A2": ["a.py", 2, "b = 2"]})
        with patch.dict(replay.HISTORY, {"toy": {4: (1, "allocation")}}):
            for source in (None, ["a.py", 1, "a = 1"], ["a.py", 2, "  "]):
                with self.subTest(source=source):
                    batch = dict(proposals=[claim, other], sources=dict(sources, A2=source))
                    result = replay.score(CASE, [], [], challenges=[batch, second])
                    self.assertTrue(result["references"][0]["challenge_proposed"])
                    self.assertFalse(result["references"][0]["challenge_sourced"])
            for mismatch in (dict(path="b.py"), dict(line=2), dict(evidence="a = 2"),
                             dict(path_checks=[{"kind": "empty"}])):
                with self.subTest(mismatch=mismatch):
                    batch = dict(second, proposals=[dict(claim, **mismatch)])
                    result = replay.score(CASE, [], [], challenges=[batch])
                    self.assertFalse(result["references"][0]["challenge_proposed"])

    def test_cli_rejects_missing_challenges_sources_or_unconfirmed_publications(self):
        history = dict(references=5, all_source_once=5, focus_delivered=5, path_evidence=5,
                       challenge_proposed=5, challenge_sourced=5, published_with_empty_votes=0)
        proof = dict(references=37, all_source_once=37)
        for defect in (dict(challenge_proposed=4), dict(challenge_sourced=4), dict(published_with_empty_votes=1)):
            with self.subTest(defect=defect), patch("sys.argv", ["replay", "--chains", ".", "--proof", "."]), \
                    patch.object(replay, "replay", side_effect=[dict(history, **defect), proof]), \
                    patch("builtins.print"), self.assertRaises(SystemExit):
                replay.main()

    def test_only_previous_misses_count_and_partial_delivery_stays_visible(self):
        requests = ["A1 +a = 1\nA2 +b = 2\nA3 +f(a, ...)", "A2 +b = 2"]
        drafts = [{"anchor": "A3", "path": "a.py", "line": 3}]
        result = replay.score(CASE, requests, drafts, missed={10})
        self.assertEqual(len(result["references"]), 1)
        row = result["references"][0]
        self.assertEqual(row["reference"], 10)
        self.assertEqual(row["old_drafts"], [0])
        self.assertEqual(row["missing"], ["A3"])
        self.assertEqual(row["repeated"], ["A2"])
        summary = replay.summarize([result])
        self.assertEqual(summary["old_draft_overlap"], 1)
        self.assertEqual(summary["any_source_delivered"], 1)
        self.assertEqual(summary["all_source_once"], 0)
        self.assertEqual(summary["missing_lines"], 1)
        self.assertIsNone(summary["challenge_proposed"])
        self.assertIsNone(summary["challenge_sourced"])

    def test_empty_set_does_not_reintroduce_already_identified_findings(self):
        self.assertFalse(replay.score(CASE, [], [], missed=set())["references"])
        with self.assertRaisesRegex(ValueError, "reference"):
            replay.score(CASE, [], [], missed={99})

    def test_wrong_draft_or_wrong_case_cannot_contribute(self):
        with self.assertRaisesRegex(ValueError, "different patch"):
            replay.score(CASE, [], [{"anchor": "A1", "path": "b.py", "line": 1}])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            replay.summarize([replay.score(CASE, [], [])] * 2)

    def test_archived_patch_integrity_is_checked_before_any_review_request(self):
        with patch.object(replay, "review_contracts") as reviewer, self.assertRaisesRegex(ValueError, "digest"):
            replay.capture(replay.INDEX.parent, "toy", {"base": "a"*40, "head": "b"*40},
                           "c"*64, raw=DIFF.encode())
        reviewer.assert_not_called()
