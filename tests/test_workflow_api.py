"""HTTP contract against a loopback service with a fresh database."""
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

from evoagent.api import ApiHandler
from evoagent.service import ReviewService
from test_operations import local_settings
from test_inbox import undecided
from test_diagnostics import DIFF, SHA, sarif


class WorkflowHTTP(unittest.TestCase):
    def test_evolution_routes_keep_cases_runs_and_rollback_in_the_signed_in_team(self):
        from unittest.mock import patch

        from evoagent.auth import Principal

        case = {"name": "our-example", "diff": DIFF}
        activate = "/v1/skills/llm-review/versions/1/activate"
        with patch.object(ApiHandler, "_principal", return_value=Principal("a", "amy", "one", "admin")):
            self.request("/v1/evaluation/cases", case, 201)
            self.request("/v1/evolution/propose", {
                "skill_name": "llm-review", "prompt": "Review the diff. Output JSON with severity, fix and test."
            }, 201)
            fingerprint = self.request("/v1/evolution/status")["validation_dataset_fingerprint"]
            self.assertEqual(len(self.request("/v1/evolution/runs")["runs"]), 1)
            self.assertTrue(self.request(activate, {})["activated"])
        with patch.object(ApiHandler, "_principal", return_value=Principal("b", "ben", "two", "admin")):
            self.assertNotIn("our-example", {x["name"] for x in self.request("/v1/evaluation/cases")["cases"]})
            self.assertNotEqual(fingerprint, self.request("/v1/evolution/status")["validation_dataset_fingerprint"])
            self.assertFalse(self.request("/v1/evolution/runs")["runs"])
            self.assertFalse(self.request(activate, {}, 404)["activated"])
            self.request("/v1/evaluation/cases", {**case, "diff": DIFF.replace("app.py", "blue.py")}, 201)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = local_settings(self.root, review_engine="local")
        self.service = ReviewService(settings)
        self.addCleanup(self.service.close)
        handler = type("Fixture", (ApiHandler,), {"settings": settings, "service": self.service,
                                                   "log_message": lambda *_: None})
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        self.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)

    def request(self, path, data=None, status=200, headers=None):
        raw = json.dumps(data).encode() if data is not None else None
        request = Request(self.url+path, raw, {"Content-Type": "application/json", **(headers or {})})
        try:
            response = build_opener(ProxyHandler({})).open(request, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            body = json.loads(response.read())
            self.assertEqual(response.status, status, body)
            return body

    def test_lost_reply_retries_return_the_original_review_without_reexecution(self):
        from unittest.mock import patch

        path = "/v1/reviews"
        data = {"repository": "org/app", "diff": DIFF, "pull_request": 3}
        key = {"Idempotency-Key": "dashboard-6ff9c17"}
        db = self.service.store
        first = self.request(path, data, 201, key)
        with patch.object(self.service, "_execute_review", side_effect=AssertionError("duplicate execution")):
            retry = self.request(path, dict(reversed(list(data.items()))), 200, key)
            self.request(path, {**data, "pull_request": 4}, 409, key)
            self.request(path, {**data, "diff": DIFF + "+more = 3\n"}, 409, key)
        self.assertEqual(retry, {"task_id": first["task_id"], "state": "SUCCESS", "replayed": True})
        task, = db.list_tasks()
        self.assertNotIn(key["Idempotency-Key"], str(db.get(task["id"])))
        self.assertEqual(len(db.list_audit("default")), 1)
        another = self.request(path, data, 201)
        self.assertNotEqual(another["task_id"], first["task_id"])

    def test_concurrent_pr_replays_share_one_dispatch_and_one_audit(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        path = "/v1/reviews?async=true"
        data = {"repository": "org/app", "diff": DIFF}
        key = {"Idempotency-Key": "job-a"}
        with patch.object(self.service.queue, "submit") as send, ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.request(path, data, 202, key), range(6)))
        self.assertEqual(len({r["task_id"] for r in results}), 1)
        self.assertEqual(sum(bool(r.get("replayed")) for r in results), 5)
        send.assert_called_once()
        self.assertEqual(len(self.service.store.list_audit("default")), 1)
        self.assertEqual(len(self.service.store.list_tasks()), 1)

    def test_scoped_keys_cannot_replay_another_actors_or_tenants_task(self):
        from evoagent.auth import Principal
        from unittest.mock import patch

        body = {"repository": "org/app", "diff": DIFF}
        header = {"Idempotency-Key": "same-key"}
        ids = set()
        for user_id, actor, tenant in (("a", "amy", "one"), ("s", "sue", "one"), ("a", "amy", "two"),
                                       ("b", "amy", "one")):
            principal = Principal(user_id, actor, tenant, "developer")
            with patch.object(ApiHandler, "_principal", return_value=principal):
                original = self.request("/v1/reviews", body, 201, header)
                retry = self.request("/v1/reviews?async=true", body, 200, header)
                self.assertEqual(original["task_id"], retry["task_id"])
                ids.add(original["task_id"])
        self.assertEqual(len(ids), 4)

    def test_replay_of_a_failed_review_does_not_resume_or_create_a_second_one(self):
        from unittest.mock import patch

        self.service.start()
        payload = {"repository": "org/demo", "diff": DIFF}
        header = {"Idempotency-Key": "failed-review"}
        with patch("evoagent.service.Workspace.prepare", side_effect=ValueError("setup unavailable")):
            self.request("/v1/reviews", payload, 400, header)
        task, = self.service.store.list_tasks()
        retry = self.request("/v1/reviews", payload, 200, header)
        self.assertEqual(retry, {"task_id": task["id"], "state": "FAILED", "replayed": True})
        self.assertEqual(self.service.store.dispatch.get(task["id"])["status"], "dead")

    def test_duplicate_key_headers_are_rejected_before_creating_a_task(self):
        from http.client import HTTPConnection
        from urllib.parse import urlsplit

        target = urlsplit(self.url)
        client = HTTPConnection(target.hostname, target.port, timeout=5)
        self.addCleanup(client.close)
        data = json.dumps({"repository": "org/app", "diff": DIFF}).encode()
        client.putrequest("POST", "/v1/reviews")
        client.putheader("Content-Length", len(data))
        client.putheader("Idempotency-Key", "first")
        client.putheader("idempotency-key", "second")
        client.endheaders(data)
        with client.getresponse() as response:
            self.assertEqual(response.status, 400)
        self.assertFalse(self.service.store.list_tasks())

    def test_invalid_idempotency_key_does_not_create_tasks(self):
        data = {"repository": "org/app", "diff": DIFF}
        for value in ("", "word space", "x"*129):
            with self.subTest(value=value):
                self.request("/v1/reviews", data, 400, {"Idempotency-Key": value})
        self.assertFalse(self.service.store.list_tasks())

    def test_invalid_review_inputs_leave_no_task_dispatch_or_audit(self):
        base = {"repository": "team/app", "pull_request": 5, "diff": DIFF}
        for overrides in ({"repository": 12}, {"repository": "  "}, {"diff": None},
                          {"diff": {}}, {"diff": "no patch here"}, {"diff": "--- a/unfinished.py\n"},
                          {"pull_request": True}, {"pull_request": 0}, {"pull_request": -1},
                          {"pull_request": 2**40}, {"repository_root": False}, {"mode": {}},
                          {"enabled_skills": {}}, {"enabled_agents": [1]}, {"base_sha": None}):
            data = {**base, **overrides}
            with self.subTest(overrides=overrides):
                self.request("/v1/reviews?async=true", data, 400)
        self.request("/v1/reviews?async=perhaps", base, 400)
        self.assertFalse(self.service.store.list_tasks())
        self.assertFalse(self.service.store.list_audit("default"))
        self.assertEqual(self.service.operations("default")["queued"], 0)

    def test_review_input_contract_is_shared_by_sync_async_and_http(self):
        for submit in (self.service.create_review, self.service.enqueue_review):
            for repo, diff, number in (("team/app", DIFF, False), (None, DIFF, 1), ("app", None, 2),
                                       ("app", "plain text", 3), ([], DIFF, 1)):
                with self.subTest(repo=repo, number=number), self.assertRaises(ValueError):
                    submit(repo, diff, number)
        self.assertFalse(self.service.store.list_tasks())
        deletion = "--- a/drop.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-unused = 1\n"
        binary = "diff --git a/old.png b/old.png\nBinary files a/old.png and b/old.png differ\n"
        for change, expected in ((deletion, "partial"), (binary, "excluded")):
            result = self.request("/v1/reviews", {"repository": "team/app", "diff": change}, 201)
            self.assertEqual(result["report"]["execution"]["coverage"]["status"], expected)

    def test_http_review_creation_and_audit_share_the_queued_transaction(self):
        from unittest.mock import patch

        db = self.service.store
        data = {"repository": "org/app", "diff": DIFF}
        with (patch.object(db, "write_audit", side_effect=RuntimeError("database diagnostic")),
              self.assertLogs("evoagent.api", "ERROR")):
            error = self.request("/v1/reviews?async=true", data, 500)
        self.assertNotIn("database diagnostic", str(error))
        self.assertFalse(db.list_tasks())
        self.assertEqual(self.service.operations("default")["queued"], 0)
        result = self.request("/v1/reviews?async=true", data, 202)
        event, = db.list_audit("default")
        self.assertEqual(event["detail"]["task_id"], result["task_id"])
        self.assertTrue(event["detail"]["async"])

    def test_locked_sqlite_writer_rejects_new_work_without_duplicate_records(self):
        from contextlib import closing
        from http.client import HTTPConnection
        import sqlite3
        from urllib.parse import urlsplit

        self.service.start()
        data = {"repository": "org/app", "diff": DIFF}
        header = {"Idempotency-Key": "transient-lock"}
        target = urlsplit(self.url)
        db = self.service.store
        with closing(sqlite3.connect(db.path)) as other:
            other.execute("BEGIN IMMEDIATE")
            client = HTTPConnection(target.hostname, target.port, timeout=4)
            self.addCleanup(client.close)
            client.request("POST", "/v1/reviews", json.dumps(data), header)
            with client.getresponse() as response:
                self.assertEqual(response.status, 503)
                self.assertEqual(response.getheader("Retry-After"), "1")
                self.assertNotIn("sqlite", response.read().decode().lower())
            self.assertFalse(db.list_tasks())
            self.assertTrue(self.request("/ready")["ready"])
            other.rollback()

        with db._connection() as borrowed:
            self.assertEqual(borrowed.execute("PRAGMA busy_timeout").fetchone()[0], 10000)
        created = self.request("/v1/reviews", data, 201, header)
        replay = self.request("/v1/reviews", data, 200, header)
        self.assertEqual(created["task_id"], replay["task_id"])
        self.assertEqual(len(db.list_audit("default")), 1)

    def test_incomplete_body_never_creates_a_review_even_if_prefix_is_valid_json(self):
        from http.client import HTTPConnection
        import socket
        from urllib.parse import urlsplit

        target = urlsplit(self.url)
        client = HTTPConnection(target.hostname, target.port, timeout=5)
        self.addCleanup(client.close)
        data = json.dumps({"repository": "org/app", "diff": DIFF}).encode()
        client.request("POST", "/v1/reviews", data, {"Content-Length": str(len(data) + 5)})
        client.sock.shutdown(socket.SHUT_WR)
        with client.getresponse() as response:
            self.assertEqual(response.status, 400)
        self.assertFalse(self.service.store.list_tasks())

    def test_lost_client_does_not_trigger_a_second_response_or_hide_a_backend_timeout(self):
        from unittest.mock import Mock, patch

        handler = object.__new__(ApiHandler)
        handler.command = "POST"
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = Mock()
        handler.wfile.write.side_effect = BrokenPipeError("peer left")
        with patch("evoagent.api.metrics") as metrics, self.assertNoLogs("evoagent.api", "ERROR"):
            with handler._api_errors():
                handler._send_json(201, {"task_id": "recorded"})
        handler.send_response.assert_called_once_with(201)
        self.assertTrue(handler.close_connection)
        metrics.inc.assert_called_once_with("http_client_disconnects_total")
        with (patch.object(self.service.store, "list_tasks", side_effect=TimeoutError("unavailable")),
              self.assertLogs("evoagent.api", "ERROR")):
            self.assertEqual(self.request("/api/tasks", status=500), {"error": "operation failed"})

    def test_http_read_errors_return_one_json_response_and_server_stays_ready(self):
        from unittest.mock import patch

        for limit in ("unknown", "-1", "0", "5000"):
            body = self.request("/api/tasks?limit=" + limit, status=400)
            self.assertIn("limit", body["error"])
        with (patch.object(self.service.store, "list_tasks", side_effect=RuntimeError("database diagnostic")),
              self.assertLogs("evoagent.api", "ERROR")):
            body = self.request("/api/tasks", status=500)
        self.assertNotIn("database diagnostic", str(body))
        self.assertTrue(self.request("/ready")["ready"])

    def test_setup_redirect_does_not_provision_or_reassign_an_installation(self):
        self.service.store.save_installation(77, "org", "team")
        for installation in (77, 78):
            with build_opener(ProxyHandler({})).open(
                f"{self.url}/github/setup?installation_id={installation}&account=other", timeout=5
            ) as response:
                self.assertEqual(response.status, 200)
        self.assertEqual(self.service.store.installation_tenant(77), "team")
        self.assertIsNone(self.service.store.installation_tenant(78))
        self.request("/github/setup?installation_id=-1", status=400)

    def test_pull_request_routes_only_to_the_bound_installation_tenant(self):
        from github_fixtures import trusted_pull
        from unittest.mock import patch

        event = {"action": "opened", "number": 8, "repository": {"full_name": "org/app"},
                 "pull_request": trusted_pull("org/app", 8, "b" * 40, SHA)}
        receive = self.service.handle_github_pull_request
        with patch.object(self.service.queue, "submit"):
            for value in (None, {}, {"id": True}, {"id": "42"}, {"id": -3}, {"id": 0}, {"id": 42}):
                with self.subTest(value=value), self.assertRaises((ValueError, PermissionError)):
                    receive({**event, "installation": value}, "id", "digest")
            self.assertIsNone(self.service.store.get_webhook("id"))
            self.service.store.save_installation(42, "org", "team")
            event["installation"] = {"id": 42}
            with self.assertRaises(PermissionError):
                receive(event, "id", "digest", tenant_id="other")
            created = receive(event, "id", "digest")
            self.assertIsNone(self.service.store.get(created["task_id"], "default"))
            self.assertIsNotNone(self.service.store.get(created["task_id"], "team"))
            self.assertTrue(receive(event, "id", "digest")["duplicate"])

    def test_release_observations_report_comparability_without_source(self):
        from unittest.mock import patch
        from evoagent.auth import Principal

        endpoint = "/api/deployments/llm-review/observations"
        config = {"stable_version": 1, "candidate_version": 2, "candidate": {"profile": "local"},
                  "shadow_percent": 100, "min_samples": 10}
        generation = self.request("/v1/deployments/llm-review", config, 201)["generation"]
        task = self.request("/v1/reviews", {"repository": "team/app", "diff": DIFF}, 201)
        child = self.service.store.get(task["task_id"])["input"]["shadow_task_id"]
        self.service._process_queued({"task_id": child, "tenant_id": "default"})
        row, = self.request(endpoint)["observations"]
        self.assertEqual(row["generation"], generation)
        self.assertEqual(row["task_id"], child)
        self.assertTrue(row["comparable"])
        self.assertEqual(row["disagreement"], 0)
        self.assertNotIn("calculate()", str(row))
        self.assertNotIn("finding_keys", str(row))
        for tenant, role, code in (("another", "auditor", 200), ("default", "developer", 403)):
            with patch.object(ApiHandler, "_principal", return_value=Principal("u", "alice", tenant, role)):
                self.assertNotIn(child, str(self.request(endpoint, status=code)))

    def test_local_deployments_validate_engine_and_bind_the_audit_generation(self):
        path = "/v1/deployments/llm-review"
        config = {"candidate_version": 2, "candidate": {"profile": "local"}, "shadow_percent": 20}
        for invalid in ({"candidate": {"profile": "classic"}}, {"shadow_percent": None}):
            self.request(path, {**config, **invalid}, 400)
        self.assertIsNone(self.request("/api/deployments/llm-review")["deployment"])
        self.assertFalse(self.service.store.list_audit("default"))
        deployment = self.request(path, config, 201)
        generation = deployment["generation"]
        self.request(path + "/rollback", {"generation": "older"}, 400)
        self.assertEqual(self.request(path + "/rollback", {"generation": generation})["status"], "rolled_back")
        events = self.service.store.list_audit("default")
        self.assertEqual([e["action"] for e in events], ["deployment.rollback", "deployment.configure"])
        self.assertEqual([e["detail"]["generation"] for e in events], [generation, generation])

    def test_dashboard_and_actions_follow_role_coverage_and_retention(self):
        from unittest.mock import patch
        from evoagent.auth import Principal

        undecided(self.service.store, "abc", "default")
        undecided(self.service.store, "def", "another")
        review = self.request("/v1/reviews", {"repository": "team/app", "diff": DIFF, "pull_request": 9,
                                              "base_sha": "b"*40, "head_sha": SHA, "sarif": sarif()}, 201)
        key = review["task_id"]
        self.request(f"/v1/tasks/{key}/feedback", {"category": "fixed", "finding_id":
            review["report"]["findings"][0]["gate"]["finding_id"]}, 201)
        data = self.request("/api/dashboard")
        self.assertEqual(data["viewer"]["role"], "admin")
        self.assertEqual(data["inbox"], {"active": 1, "pending": 1})
        row, = [r for r in data["tasks"] if r["id"] == key]
        self.assertEqual((row["coverage"], row["findings"]), ("complete", 1))
        self.assertNotIn("calculate()", json.dumps(row))
        feedback, = self.request(f"/v1/tasks/{key}/feedback")["cases"]
        self.assertEqual(feedback["label_status"], "pending")
        for role in ("developer", "auditor"):
            with patch.object(ApiHandler, "_principal", return_value=Principal("u", "alice", "default", role)):
                viewer = self.request("/api/dashboard")
                self.assertEqual(viewer["viewer"]["role"], role)
                self.assertNotIn("manage", viewer["viewer"]["permissions"])
                self.assertIsNone(viewer["inbox"]["pending"])
                task = self.request("/v1/tasks/" + key)
                self.assertFalse(task["actions"]["repairable"])
                self.assertFalse(task["actions"]["export"])
                self.assertEqual(task["actions"]["feedback"], role == "developer")
                self.assertFalse(task["actions"]["resume"])
                self.assertFalse(task["actions"]["cancel"])
                self.request("/v1/labels", status=403)
                self.request("/api/queue/dead-letters", status=403)
                if role == "auditor":
                    self.request("/v1/cases", status=403)
                    self.assertIsNone(viewer["inbox"]["active"])

    def test_case_decision_and_label_curation_are_audited(self):
        undecided(self.service.store, "abc", "default")
        case, = self.request("/v1/cases?active=true")["cases"]
        url = f"/v1/cases/{case['id']}/actions"
        self.request(url, {"action": "accept", "head_sha": SHA}, 400)
        changed = self.request(url, {"action": "reject", "reason": "no valid consumer", "head_sha": SHA})
        self.assertEqual(changed["state"], "rejected")
        self.assertFalse(self.request("/v1/cases?active=true")["cases"])
        review = self.request("/v1/reviews", {"repository": "team/app", "diff": DIFF, "pull_request": 3,
                                              "base_sha": "b"*40, "head_sha": SHA, "sarif": sarif()}, 201)
        finding_id = review["report"]["findings"][0]["gate"]["finding_id"]
        path = "/v1/tasks/" + review["task_id"] + "/feedback"
        for _ in range(2):
            self.request(path, {"category": "fixed", "finding_id": finding_id, "event_key": "saved"}, 201)
        feedback, = self.request("/v1/labels?pending=true")["labels"]
        self.request(f"/v1/labels/{feedback['id']}/decision", {"approve": True, "reason": "verified"})
        self.assertFalse(self.request("/v1/labels?pending=true")["labels"])
        events = {e["action"] for e in self.service.store.list_audit("default")}
        self.assertTrue({"case.reject", "feedback.record", "feedback.adjudicate"} <= events)

    def test_repair_without_confirmed_evidence_or_policy_cannot_write(self):
        review = self.request("/v1/reviews", {"repository": "team/app", "diff": DIFF, "pull_request": 3,
                                              "base_sha": "b"*40, "head_sha": SHA, "sarif": sarif()}, 201)
        url = "/v1/tasks/" + review["task_id"] + "/fix"
        self.request(url, {"finding_id": "abc"}, 403)
        self.request("/v1/repairs/" + "a"*32 + "/approve", {"digest": "b"*64,
                     "head_sha": SHA, "reason": "Review completed"}, 403)
        self.assertEqual([e["action"] for e in self.service.store.list_audit("default")], ["review.create"])

    def test_operator_console_serves_all_entrypoint_modules_and_public_session_hint(self):
        self.assertFalse(self.request("/health")["auth_required"])
        for path in ("/", "/assets/app.js", "/assets/ui.js", "/assets/reports.js", "/assets/operations.js",
                     "/assets/login.css", "/assets/app.css"):
            with build_opener(ProxyHandler({})).open(self.url+path, timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read())

    def test_retention_requires_explicit_bool_and_export_policy(self):
        review = self.request("/v1/reviews", {"repository": "team/app", "diff": DIFF}, 201)
        self.request("/v1/tasks/" + review["task_id"] + "/export", {}, 403)
        self.assertTrue(self.request("/v1/retention", {})["preview"])
        self.request("/v1/retention", {"apply": "true"}, 400)

    def test_metrics_export_publication_and_usage_windows_without_spurious_zero_cost(self):
        with build_opener(ProxyHandler({})).open(self.url + "/metrics", timeout=5) as response:
            text = response.read().decode()
        for key in ("pending_github_updates", "awaiting_receipts", "oldest_publication_seconds",
                    "failed_publications_window", "uncertain_window", "published_window",
                    "model_retries_window", "unknown_usage_window"):
            self.assertIn(f"evoagent_{key} 0", text)
        self.assertNotIn("evoagent_model_reported_usd_window", text)
        self.assertNotIn("evoagent_model_estimated_usd_window", text)

    def test_unknown_spend_is_not_rendered_as_zero(self):
        from evoagent.report import to_markdown
        report = {"execution": {"cost_usd": None, "estimated_cost_usd": None, "reported_cost_usd": None,
                                "total_tokens": None}, "run_mode": {"effective": "agentic"}}
        text = to_markdown(report)
        self.assertIn("unknown", text)
        self.assertNotIn("$0.00000000", text)
