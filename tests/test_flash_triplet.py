import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.compare_pro_flash import FLASH_MODEL


DIFF = "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-old\n+new\n"
PIN = dict(id="abc", repo="https://github.com/example/demo", base="a" * 40, head="b" * 40,
           pr_number=12, reviewed_sha256=hashlib.sha256(DIFF.encode()).hexdigest(),
           labels_sha256="c" * 64, revision="d" * 40)
CASE = dict(id=PIN["id"], repository="example/demo", pull_request=12, diff=DIFF, expected_findings=[],
            source={"base_sha": PIN["base"], "head_sha": PIN["head"], "label_indices": []})
CALL = dict(input_tokens=12, output_tokens=4, model=FLASH_MODEL, ok=True)
FINDING = dict(path="value.py", line=1, title="Bad", explanation="Wrong result.")


class FakeFlash:
    model = FLASH_MODEL
    base_url = "https://example.invalid/v2"
    provider = "deepseek"
    api_key = "never-save-this"

    def complete_json(self, role, system, user, ledger, max_tokens):
        ledger.record_model(role, self.provider, self.model, CALL, 10)
        return {"findings": [FINDING, FINDING, dict(FINDING, line=0)]}


class FlashTripletTests(unittest.TestCase):
    def test_official_runner_deadline_covers_the_frozen_task_budget(self):
        from scripts.flash_triplet import official
        with tempfile.TemporaryDirectory() as root, patch("scripts.flash_triplet.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"{}"
            official("ocr", PIN, Path(root), Path(root), FakeFlash())
        args = run.call_args.args[0]
        minutes = int(args[args.index("--timeout") + 1])
        self.assertEqual(minutes * 60, 1800)
        self.assertGreater(run.call_args.kwargs["timeout"], minutes * 60)

    def test_one_pass_keeps_even_duplicates_and_bad_locations_for_blind_review(self):
        from scripts.flash_triplet import review
        row = review(CASE, FakeFlash(), "single")
        self.assertEqual(row["findings"], [FINDING, FINDING, dict(FINDING, line=0)])

    def test_checkout_arm_runs_product_budgets_without_evaluation_prompt(self):
        from evoagent.contract_runtime import ContractReviewer
        from evoagent.llm import JsonChatClient
        from scripts.flash_triplet import review

        def product(reviewer, diff, *, root, base_sha, head_sha, capture_trace):
            self.assertEqual((diff, root, base_sha, head_sha), (DIFF, Path("."), PIN["base"], PIN["head"]))
            self.assertIs(type(reviewer.client), JsonChatClient)
            self.assertEqual(reviewer.client.model, FLASH_MODEL)
            capture_trace.update(model_call_log=[CALL], drafts=[FINDING])
            return [], {"repository_context": {"available": True}, "collaboration": {"manual_review": 1}}

        with patch.object(ContractReviewer, "run", product):
            row = review(CASE, FakeFlash(), "repository", checkout=Path("."))
        self.assertEqual(row["usage"], [CALL])
        self.assertEqual(row["trace"]["drafts"], [FINDING])
        self.assertEqual(row["summary"]["collaboration"]["manual_review"], 1)

    def test_production_limit_stops_repository_before_first_request(self):
        from evoagent.config import Settings
        from evoagent.runtime import RuntimeBudgetExceeded
        from scripts.flash_triplet import review
        settings = replace(Settings.from_env(), agent_token_budget=1)
        with tempfile.TemporaryDirectory() as folder, patch("evoagent.llm.JsonChatClient.complete_json") as client, \
                patch("evoagent.contract_runtime._checkout_reason", return_value=""), \
                patch("evoagent.review.recall.review_context", return_value=[]), \
                patch("subprocess.check_output", return_value=b""):
            with self.assertRaises(RuntimeBudgetExceeded):
                review(CASE, FakeFlash(), "repository", checkout=Path(folder), settings=settings)
            client.assert_not_called()

    def test_cache_retries_incomplete_and_rejects_changed_executable_or_settings(self):
        from scripts.flash_triplet import run
        with tempfile.TemporaryDirectory() as folder, patch("scripts.flash_triplet.input_case", return_value=CASE), \
                patch("scripts.flash_triplet.review") as reviewer:
            root = Path(folder)
            executable = root / "ocr"
            executable.write_bytes(b"v1")
            reviewer.side_effect = [dict(ms=1, usage=[], findings=[]), dict(ms=2, usage=[CALL], findings=[])]
            self.assertFalse(run(PIN, "single", root, FakeFlash(), executable))
            self.assertTrue(run(PIN, "single", root, FakeFlash(), executable))
            self.assertTrue(run(PIN, "single", root, FakeFlash(), executable))
            self.assertEqual(reviewer.call_count, 2)
            self.assertNotIn(FakeFlash.api_key, (root / "abc.single").read_text())
            with patch.dict("os.environ", EVOAGENT_AGENT_TOKEN_BUDGET="9876"):
                with self.assertRaises(ValueError):
                    run(PIN, "single", root, FakeFlash(), executable)
            executable.write_bytes(b"v2")
            with self.assertRaises(ValueError):
                run(PIN, "single", root, FakeFlash(), executable)

    def test_retry_history_preserves_known_usage_and_marks_unavailable_costs(self):
        from scripts import blind_review, flash_triplet
        with tempfile.TemporaryDirectory() as folder, patch("scripts.flash_triplet.input_case", return_value=CASE), \
                patch("scripts.flash_triplet.review") as reviewer:
            root = Path(folder)
            config = {"model": FLASH_MODEL}
            reviewer.side_effect = [RuntimeError("private data"), dict(ms=10, usage=[dict(CALL, ok=False)], findings=[]),
                                    dict(ms=20, usage=[CALL], findings=[])]
            for expected in (False, False, True):
                self.assertEqual(flash_triplet.run(PIN, "single", root, FakeFlash(), None, config=config), expected)
            run, comments = blind_review.read_run(root, PIN, "single", config)
            self.assertFalse(comments)
            self.assertEqual(run["attempts"], 3)
            self.assertEqual(run["input_tokens"], 24)
            self.assertEqual(run["output_tokens"], 8)
            self.assertEqual(run["attempts_missing_usage"], 1)
            self.assertGreaterEqual(run["ms"], 30)
            self.assertNotIn("private data", (root / "abc.single.attempt-1").read_text())

    def test_unseen_arm_never_receives_references_and_checks_patch_digest(self):
        from scripts.flash_triplet import input_case
        with patch("scripts.flash_triplet.git") as git:
            git.side_effect = [b"rev\n", b"base\n", b"", b"diff"] * 2
            pin = dict(id="abc", repo="https://github.com/example/demo", base="base", head="rev",
                       pr_number=12, reviewed_sha256=hashlib.sha256(b"diff").hexdigest(),
                       findings=["POISON"], labels=["SECRET"])
            result = input_case(pin, Path("."))
            self.assertNotIn("POISON", str(result))
            self.assertNotIn("SECRET", str(result))
            self.assertFalse(result["expected_findings"])
            with self.assertRaises(ValueError):
                input_case(dict(pin, reviewed_sha256="a" * 64), Path("."))

    def test_incomplete_ali_review_is_retained_but_blocks_success(self):
        from scripts.flash_triplet import is_complete
        row = dict(llm={"model": FLASH_MODEL}, status="complete", summary={
            "input_tokens": 3, "output_tokens": 2, "comments": 0, "files_reviewed": 1}, comments=[])
        self.assertTrue(is_complete(row))
        for bad in (dict(status="partial"), dict(llm={"model": "other"}), dict(comments=[{}]),
                    dict(summary={}), dict(retry_report={"failed_requests": 1})):
            self.assertFalse(is_complete(dict(row, **bad)))

    def test_blind_packet_omits_arm_and_reference_metadata_and_preserves_comments(self):
        from scripts.blind_review import packet
        finding = dict(title="Mismatched output", explanation="Expect {} but got []", path="value.py",
                       line=8, source="private role", confidence=0.9)
        case = {"id": "sample", "expected_findings": [{"path": "value.py", "start_line": 4, "end_line": 6}],
                "source": {"label_indices": [3]}}
        labels = [{}, {}, {}, {"message": "Expect empty map", "producer": "source name"}]
        raw = {"single": [finding], "repository": [finding], "ocr3": []}
        public, mapping = packet(case, labels, raw)
        for term in ("private role", "source name", "repository", "single", "ocr3", "confidence"):
            self.assertNotIn(term, str(public))
        self.assertEqual(set(mapping.values()), {("single", 0), ("repository", 0)})
        self.assertEqual(len(public["comments"]), 2)
        self.assertEqual(public["references"][3]["message"], "Expect empty map")

    def test_blind_same_reference_earns_one_hit_per_arm_and_never_more(self):
        from scripts.blind_review import combine
        f = dict(title="Wrong output", explanation="Returns one", path="value.py", line=1)
        labels = {"findings": [{"message": "Wrong total"}]}
        case = {"id": "example", "diff": DIFF, "repository": "example/project",
                "expected_findings": [{"path": "value.py", "start_line": 1, "end_line": 1}],
                "source": {"label_indices": [0]}}
        pin = dict(repo="https://github.com/example/project", pr_number=3)
        records = {"single": ({"comments": []}, [f, f]), "repository": ({"comments": []}, [f]),
                   "ocr3": ({"comments": []}, [])}
        verdicts = {f"C{i}": dict(judgment="hit", reason="Same failure", reference=0) for i in range(3)}
        packet = combine(pin, records, labels, case)
        report = combine(pin, records, labels, case, {"packet_sha256": packet["packet_sha256"], "grades": verdicts})
        self.assertCountEqual([item["judgment"] for item in report["single"]["comments"]], ["hit", "D"])
        self.assertEqual(report["repository"]["comments"][0]["judgment"], "hit")
        self.assertEqual(report["single"]["comments"][0]["candidate"], 0)

    def test_replacing_raw_text_or_reordering_sources_invalidates_a_grade(self):
        from scripts.blind_review import combine
        records = {"single": ({"comments": []}, [FINDING]), "repository": ({"comments": []}, []),
                   "ocr3": ({"comments": []}, [])}
        labels = {"findings": []}
        packet = combine(PIN, records, labels, CASE)
        verdicts = {"C0": {"judgment": "F", "reason": "no regression"}}
        with self.assertRaises(ValueError):
            combine(PIN, records, labels, CASE, verdicts)
        grades = {"packet_sha256": packet["packet_sha256"], "grades": verdicts}
        records["single"][1][0] = dict(FINDING, explanation="Different")
        with self.assertRaises(ValueError):
            combine(PIN, records, labels, CASE, grades)
        records["single"][1].clear()
        records["repository"][1].append(FINDING)
        with self.assertRaises(ValueError):
            combine(PIN, records, labels, CASE, grades)

    def test_unpublishable_location_cannot_earn_credit_in_any_arm(self):
        from scripts.blind_review import combine
        labels = {"findings": [{"message": "wrong result"}]}
        case = dict(CASE, expected_findings=[{"path": "value.py", "start_line": 1, "end_line": 1}],
                    source=dict(CASE["source"], label_indices=[0]))
        for arm in ("single", "repository", "ocr3"):
            records = {a: ({"comments": []}, [dict(FINDING, line=0)] if a == arm else []) for a in
                       ("single", "repository", "ocr3")}
            packet = combine(PIN, records, labels, case)
            self.assertFalse(packet["comments"]["C0"].get("added_line", True))
            grades = {"packet_sha256": packet["packet_sha256"],
                      "grades": {"C0": {"judgment": "hit", "reference": 0, "reason": "correct"}}}
            with self.assertRaises(ValueError):
                combine(PIN, records, labels, case, grades)

    def test_scoring_rebuilds_labels_raw_grades_and_frozen_run_profile(self):
        from scripts import blind_review, flash_triplet
        from scripts.paired_gate import evaluate
        labels = {"pr_key": PIN["id"], "pr": {k: PIN[k] for k in ("repo", "pr_number", "base", "head")},
                  "findings": [dict(message=msg, file="value.py", start_line=1, end_line=1, tp_fp="tp",
                                    category="reliability", scope="introduced-by-pr", severity="medium")
                               for msg in ("Wrong result", "Slow retry")]}
        gold = json.dumps(labels).encode()
        pin = dict(PIN, labels_sha256=hashlib.sha256(gold).hexdigest())
        with tempfile.TemporaryDirectory() as folder, patch("scripts.blind_review.input_case", return_value=CASE):
            from evoagent.review_profile import review_profile
            root = Path(folder)
            (root / "abc.gold").write_bytes(gold)
            (root / "pinned.json").write_text(json.dumps([pin]))
            executable = root / "ocr"
            executable.write_bytes(b"v1")
            settings = flash_triplet.Settings.from_env()
            config = flash_triplet.profile(FakeFlash(), executable, settings)
            runtime = review_profile(settings, FakeFlash(), "checkout")
            flash_triplet.freeze(root, [pin], config)
            for arm in flash_triplet.ARMS:
                row = dict(**flash_triplet.identity(pin, arm, config), complete=True, ms=9, usage=[CALL],
                           findings=[], previous_attempts=[])
                if arm == "repository":
                    row.update(findings=[FINDING], trace={"drafts": [FINDING, FINDING]},
                               summary={"repository_context": {"available": True},
                                        "execution": {"runtime": runtime},
                                        "collaboration": {"manual_review": 1, "candidate_findings": 2,
                                                          "quality": "pending"}})
                if arm == "ocr3":
                    row.update(data={"status": "complete", "llm": {"model": FLASH_MODEL}, "comments": [],
                                     "summary": dict(CALL, comments=0, files_reviewed=1)})
                (root / f"abc.{arm}").write_text(json.dumps(row))
            blind_review.reconstruct(root, [pin], PIN["revision"], prepare=True)
            packet = json.loads((root / "abc.blind").read_bytes())
            grades = {"packet_sha256": packet["packet_sha256"],
                      "grades": {"C0": {"judgment": "hit", "reference": 0, "reason": "Same regression"}}}
            (root / "abc.grades").write_text(json.dumps(grades))
            report = blind_review.reconstruct(root, [pin], PIN["revision"])
            score = evaluate([pin], report, root=root)
            self.assertTrue(score["passed"], score)
            self.assertEqual(score["arms"]["repository"]["recall"], .5)
            self.assertEqual(report["per_case"][0]["repository"]["runtime"], runtime)
            self.assertTrue(evaluate([pin], dict(report, gate=score), root=root)["passed"])
            self.assertFalse(evaluate([pin], dict(report, gate={}), root=root)["passed"])
            self.assertFalse(evaluate([pin], report)["passed"])
            for key, value in (("references", [0]), ("labels_sha256", "a" * 64), ("grades_sha256", "e" * 64)):
                altered = dict(report, per_case=[dict(report["per_case"][0], **{key: value})])
                self.assertFalse(evaluate([pin], altered, root=root)["passed"], key)
            for file in ("abc.gold", "abc.blind", "abc.grades", "abc.repository", "run-profile.json"):
                path = root / file
                original = path.read_bytes()
                path.write_text(json.dumps(dict(json.loads(original), extra=1)))
                self.assertFalse(evaluate([pin], report, root=root)["passed"], file)
                path.write_bytes(original)
            path = root / "abc.repository"
            row = json.loads(path.read_bytes())
            for wrong in ({"model": "other"}, {"context_mode": "patch"}, {"budgets": {"timeout_seconds": 1}}):
                row["summary"]["execution"]["runtime"] = dict(runtime, **wrong)
                path.write_text(json.dumps(row))
                with self.assertRaises(ValueError):
                    blind_review.read_run(root, pin, "repository", config)
            with patch("scripts.blind_review.reconstruct", return_value=report):
                report["per_case"][0]["repository"]["quality"] = "incomplete"
                blocked = evaluate([pin], report, root=root)
                self.assertFalse(blocked["passed"])
                self.assertIn("incomplete", str(blocked["reasons"]))
                self.assertEqual(blocked["arms"]["repository"]["hits"], 1)
                report["per_case"][0]["repository"]["quality"] = "pending"
                report["per_case"][0]["repository"]["comments"][0]["judgment"] = "U"
                self.assertIn("unresolved judgments", str(evaluate([pin], report, root=root)["reasons"]))
