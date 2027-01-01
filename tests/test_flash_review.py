"""Offline contracts for the isolated Flash review runner."""

import hashlib
import io
import json
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

from diffledger.flash_review import FlashReviewError, run_flash_review
from evoagent.service import ReviewService


DIFF = "--- a/orders.py\n+++ b/orders.py\n@@ -1 +1 @@\n-old = 1\n+total = 2\n"
MODEL = "review-deployment-v4"
ENDPOINT = "https://review.example.com/v2"
DEPLOYMENT = {"DIFFLEDGER_REVIEW_BASE_URL": ENDPOINT, "DIFFLEDGER_REVIEW_MODEL": MODEL}
BASE = "a" * 40
HEAD = "b" * 40


def review(diff=DIFF, key="fixture"):
    return run_flash_review("demo/orders", 7, diff, BASE, HEAD, key)


def response(request, timeout):
    # Exercise the actual JSON client, ledger, planning, workers and final gates.
    action = {"action": "final", "delegations": [], "findings": [],
              "decisions": [], "revision_requests": [], "accepted_finding_indices": []}
    return io.BytesIO(json.dumps({
        "model": MODEL,
        "choices": [{"message": {"content": json.dumps(action)}}],
        "usage": {"prompt_tokens": 17, "completion_tokens": 3},
    }).encode())


class FlashReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DEPLOYMENT))
        self.send = self.enterContext(patch("urllib.request.urlopen", side_effect=response))

    def test_missing_or_invalid_deployment_stops_before_authentication(self):
        for url, model in (
            ("", MODEL), (ENDPOINT, ""), (ENDPOINT, "bad\nmodel"),
            ("http://review.example.com", MODEL), ("https://user@review.example.com", MODEL),
            (ENDPOINT + "?query=value", MODEL), (ENDPOINT + "#fragment", MODEL),
            ("https://review.example.com\\@other.invalid", MODEL),
            (ENDPOINT + "/chat/completions", MODEL), ("https://invalid..org", MODEL),
            ("https://invalid.org:99999", MODEL), (ENDPOINT + "/../other", MODEL),
        ):
            with self.subTest(url=url, model=model), patch.dict("os.environ", {
                "DIFFLEDGER_REVIEW_BASE_URL": url, "DIFFLEDGER_REVIEW_MODEL": model,
            }), self.assertRaises(FlashReviewError):
                review()
        self.send.assert_not_called()

    def test_diff_only_and_flash_only_with_an_isolated_database(self):
        service_review = ReviewService.create_review
        with patch("evoagent.config.load_dotenv", side_effect=AssertionError), patch.object(
            ReviewService, "create_review", autospec=True, side_effect=service_review,
        ) as run:
            report = review()
        service = run.call_args.args[0]
        self.assertFalse(Path(service.settings.db_path).exists())
        self.assertFalse(service.settings.auto_post_review or service.settings.github_token)
        self.assertFalse(service.settings.github_context or service.settings.repair_test_command)
        self.assertFalse(service.settings.memory_enabled)
        limits = service.policies.resolve("default", "demo/orders").rules
        self.assertLessEqual(limits["max_calls"], 16)
        self.assertLessEqual(limits["max_tokens"], 128_000)
        self.assertEqual(limits["models"], [MODEL])
        self.assertEqual(limits["model_endpoints"], [ENDPOINT])
        for call in self.send.call_args_list:
            request = call.args[0]
            self.assertEqual(request.full_url, ENDPOINT + "/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture")
            data = json.loads(request.data)
            self.assertEqual(data["model"], MODEL)
            self.assertEqual(data["thinking"], {"type": "disabled"})
            self.assertGreater(data["max_tokens"], 0)
        self.assertEqual(report["run_mode"]["effective"], "agentic")
        execution = report["execution"]
        self.assertEqual(execution["snapshot"]["mode"], "diff")
        self.assertEqual(execution["revision"]["base_sha"], BASE)
        self.assertEqual(execution["revision"]["head_sha"], HEAD)
        self.assertEqual(execution["revision"]["diff_sha256"], hashlib.sha256(DIFF.encode()).hexdigest())
        self.assertEqual(execution["coverage"]["status"], "complete")
        self.assertEqual(execution["llm_calls"], self.send.call_count)
        self.assertEqual(execution["total_tokens"], 20 * self.send.call_count)
        self.assertGreaterEqual(execution["llm_calls"], 3)
        self.assertEqual(execution["failed_model_calls"], 0)
        self.assertNotIn("fixture", json.dumps(report))

    def test_redirect_does_not_forward_the_environment_secret(self):
        from urllib.request import HTTPRedirectHandler

        review()
        req = self.send.call_args.args[0]
        redirected = HTTPRedirectHandler().redirect_request(
            req, None, 302, "Found", {}, "https://untrusted.invalid/redirect",
        )
        self.assertIsNone(redirected.get_header("Authorization"))
        self.assertIsNone(redirected.data)

    def test_redirected_response_cannot_claim_the_pinned_identity(self):
        def redirected(request, timeout):
            reply = response(request, timeout)
            reply.url = "https://untrusted.invalid/chat/completions"
            return reply

        self.send.side_effect = redirected
        with self.assertRaises(FlashReviewError):
            review()

    def test_wrong_or_absent_model_identity_cannot_count_as_flash(self):
        for returned in (None, "different-deployment"):
            def unexpected(request, timeout):
                body = json.load(response(request, timeout))
                if returned:
                    body["model"] = returned
                else:
                    del body["model"]
                return io.BytesIO(json.dumps(body).encode())

            self.send.side_effect = unexpected
            with self.subTest(model=returned), self.assertRaises(FlashReviewError):
                review()

    def test_many_small_modules_leave_room_for_final_review_under_the_existing_cap(self):
        diff = "".join(DIFF.replace("orders.py", f"module{i}/orders.py") for i in range(23))
        report = review(diff)
        run = report["execution"]
        self.assertEqual(run["coverage"]["reasons"], [])
        self.assertEqual(run["coverage"]["reviewed"], 23)
        self.assertLessEqual(self.send.call_count, 14)
        self.assertEqual(run["model_call_log"][-1]["role"], "lead")
        self.assertIn("critic", {call["role"] for call in run["model_call_log"]})

    def test_partial_coverage_is_not_presented_as_clean(self):
        deleted = "--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-removed = 3\n"
        report = review(DIFF + deleted)
        coverage = report["execution"]["coverage"]
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(coverage["unreviewed"], 1)
        self.assertEqual(report["risk"], "unknown")

    def test_rejects_fallback_failed_workers_and_wrong_model(self):
        for case in ("local", "absent", "lead-only", "failed", "other-model", "no-worker"):
            with self.subTest(case=case):
                report = review()
                execution = report["execution"]
                calls = execution["model_call_log"]
                if case == "local":
                    report["run_mode"]["effective"] = "local"
                elif case == "absent":
                    calls.clear()
                elif case == "lead-only":
                    for item in calls:
                        item["role"] = "lead"
                elif case == "failed":
                    for item in calls:
                        item["ok"] = False
                    execution["failed_model_calls"] = len(calls)
                elif case == "other-model":
                    calls[0]["model"] = "unexpected"
                else:
                    report["collaboration"]["worker_results"].clear()
                with patch.object(ReviewService, "create_review", return_value={
                    "report": report, "state": "SUCCESS",
                }), self.assertRaises(FlashReviewError):
                    review()

    def test_unreviewable_input_and_missing_key_never_call_provider(self):
        for args in ({"key": "  "}, {"diff": "not a diff"}, {"diff": DIFF * 8193},
                     {"diff": "--- a/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"}):
            with self.subTest(size=len(args.get("diff", ""))), self.assertRaises(FlashReviewError):
                review(**args)
        self.send.assert_not_called()

    def test_rejected_account_request_is_not_replayed_or_echoed(self):
        from urllib.error import HTTPError

        for status in (401, 402, 403, 422):
            with self.subTest(status=status):
                self.send.reset_mock()
                self.send.side_effect = HTTPError("private-url", status, "private-reason", {}, io.BytesIO(b"private-body"))
                key = "private-fixture"
                try:
                    review(key=key)
                except FlashReviewError as exc:
                    self.assertEqual(1, self.send.call_count)
                    self.assertEqual("Flash unavailable (HTTP %d)." % status, str(exc))
                    self.assertNotIn("private-", traceback.format_exc())
                else:
                    self.fail("A rejected provider request cannot produce a Flash report")

    def test_worker_rejection_preserves_the_provider_status(self):
        from urllib.error import HTTPError

        def reject_worker(request, timeout):
            if self.send.call_count == 1:
                return response(request, timeout)
            raise HTTPError("private", 402, "private", {}, None)

        self.send.side_effect = reject_worker
        with self.assertRaisesRegex(FlashReviewError, "HTTP 402"):
            review()
        self.assertEqual(2, self.send.call_count)

    def test_transient_unavailability_still_allows_a_verified_retry(self):
        from urllib.error import HTTPError

        def transient(request, timeout):
            if self.send.call_count == 1:
                raise HTTPError("private", 503, "private", {}, None)
            return response(request, timeout)

        self.send.side_effect = transient
        result = review()
        self.assertEqual("agentic", result["run_mode"]["effective"])
        self.assertGreater(self.send.call_count, 2)

    def test_exhausted_failures_have_safe_diagnostics(self):
        from urllib.error import HTTPError

        for failure, expected in (
            (HTTPError("private", 429, "private", {}, None), "HTTP 429"),
            (TimeoutError("private"), "network"),
            (lambda *a, **kw: io.BytesIO(b"private-content"), "response"),
        ):
            with self.subTest(expected=expected):
                self.send.side_effect = failure
                with self.assertRaises(FlashReviewError) as caught:
                    review()
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn("private", str(caught.exception))

    def test_provider_errors_never_expose_key_or_diff(self):
        self.send.side_effect = RuntimeError("fixture " + DIFF)
        try:
            review()
        except FlashReviewError:
            trace = traceback.format_exc()
            self.assertNotIn("total = 2", trace)
            self.assertNotIn("fixture", trace)
        else:
            self.fail("Provider failure was swallowed")
