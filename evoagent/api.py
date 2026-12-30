import hashlib
import json
import logging
import mimetypes
import os
import re
import signal
import threading
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict

from diffledger.resources import resource_directory

from .access import valid_installation
from .config import Settings
from .auth import Principal, ROLE_PERMISSIONS
from .github import verify_signature
from .github_updates import check_preview
from .metrics import metrics
from .modes import public_taxonomy
from .report import to_markdown
from .service import ReviewConflict, ReviewService
from .store import ReviewStoreBusy


TASK = re.compile(r"^/v1/tasks/([0-9a-f-]+)$")
REPORT = re.compile(r"^/v1/tasks/([0-9a-f-]+)/report$")
FIX = re.compile(r"^/v1/tasks/([0-9a-f-]+)/fix$")
FEEDBACK = re.compile(r"^/v1/tasks/([0-9a-f-]+)/feedback$")
CANCEL = re.compile(r"^/v1/tasks/([0-9a-f-]+)/cancel$")
RESUME = re.compile(r"^/v1/tasks/([0-9a-f-]+)/resume$")
ROLLBACK = re.compile(r"^/v1/skills/([A-Za-z0-9_-]+)/versions/(\d+)/activate$")
SKILL_ARTIFACT_VERSIONS = re.compile(r"^/v1/skill-evolution/([a-z0-9_-]+)/versions$")
SKILL_ARTIFACT_ACTIVATE = re.compile(
    r"^/v1/skill-evolution/([a-z0-9_-]+)/versions/(\d+)/activate$"
)
WEB_ROOT = str(resource_directory("web"))


class ReviewHTTPServer(ThreadingHTTPServer):
    """Bound the accepted work and drain it before the service closes its database."""

    request_queue_size = 128
    _BUSY = (b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\n"
             b"Content-Type: application/json\r\nConnection: close\r\n"
             b'Content-Length: 23\r\n\r\n{"error":"server busy"}')

    def __init__(self, address, handler, *, workers=16):
        self._workers = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="review-http")
        # One waiting request per worker. Keep the executor's own queue bounded.
        self._slots = threading.BoundedSemaphore(workers * 2)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        request.settimeout(30)
        if not self._slots.acquire(timeout=0.25):
            metrics.inc("http_busy_total")
            try:
                request.sendall(self._BUSY)
            finally:
                self.shutdown_request(request)
            return
        try:
            self._workers.submit(self._serve, request, client_address)
        except RuntimeError:
            self._slots.release()
            raise

    def _serve(self, request, address):
        try:
            self.process_request_thread(request, address)
        finally:
            self._slots.release()

    def server_close(self):
        super().server_close()
        self._workers.shutdown(wait=True)


class ApiHandler(BaseHTTPRequestHandler):
    service: ReviewService
    settings: Settings
    server_version = "DiffLedger/0.3"

    def log_message(self, fmt: str, *args: Any) -> None:
        print("%s - %s" % (self.address_string(), fmt % args))

    def _send_bytes(self, status: int, content_type: str, body: bytes, *, location: str = "") -> None:
        # A peer may leave after a successful commit. Only catch socket errors
        # at the response boundary, never application or upstream failures.
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            if status == 503:
                self.send_header("Retry-After", "1")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            metrics.inc("http_client_disconnects_total")

    def _principal(self, permission: str = "read") -> Principal:
        if not self.settings.auth_required:
            return Principal(
                "local", "local-development", self.settings.default_tenant_id, "admin"
            )
        principal = self.service.auth.authenticate(self.headers.get("Authorization", ""))
        self.service.auth.require(principal, (permission,))
        return principal

    def _authenticate_or_send(self, permission: str = "read"):
        try:
            return self._principal(permission)
        except PermissionError as exc:
            self._send_json(401, {"error": str(exc)})
            return None

    def _send_json(self, status: int, value: Dict[str, Any]) -> None:
        body = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _send_text(self, status: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        self._send_bytes(status, content_type, text.encode("utf-8"))

    def _serve_file(self, filename: str) -> None:
        path = os.path.abspath(os.path.join(WEB_ROOT, filename))
        if not path.startswith(WEB_ROOT + os.sep) and path != WEB_ROOT:
            self._send_json(404, {"error": "not found"})
            return
        try:
            with open(path, "rb") as handle:
                body = handle.read()
        except OSError:
            self._send_json(404, {"error": "not found"})
            return
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            content_type += "; charset=utf-8"
        self._send_bytes(200, content_type, body)

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("invalid Content-Length")
        limit = self.settings.max_diff_bytes + 256 * 1024
        if length <= 0 or length > limit:
            raise ValueError("request body is empty or too large")
        try:
            body = self.rfile.read(length)
        except (ConnectionError, TimeoutError) as exc:
            raise ValueError("incomplete request body") from exc
        if len(body) != length:
            raise ValueError("incomplete request body")
        return body

    @staticmethod
    def _read_json(body: bytes) -> Dict[str, Any]:
        try:
            value = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("request body must be valid UTF-8 JSON")
        if not isinstance(value, dict):
            raise ValueError("JSON root must be an object")
        return value

    @contextmanager
    def _api_errors(self):
        try:
            yield
        except ReviewStoreBusy:
            metrics.inc("review_admission_busy_total")
            self._send_json(503, {"error": "review storage busy"})
        except ReviewConflict as exc:
            self._send_json(409, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(403, {"error": str(exc)})
        except Exception:
            metrics.inc("http_errors_total")
            logging.getLogger(__name__).exception("Request failed in %s handler", self.command)
            self._send_json(500, {"error": "operation failed"})

    @staticmethod
    def _limit(query, default):
        raw = query.get("limit")
        if raw is None:
            return default
        if len(raw) != 1 or not re.fullmatch(r"[0-9]{1,3}", raw[0]) or not 1 <= int(raw[0]) <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        return int(raw[0])

    def do_GET(self) -> None:
        with self._api_errors():
            self._get()

    def _get(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query = urllib.parse.parse_qs(parsed_url.query)
        if path == "/ready":
            result = self.service.readiness()
            self._send_json(200 if result["ready"] else 503, result)
            return
        if self.settings.process_role in ("worker", "publisher") and path not in ("/health", "/metrics"):
            self._send_json(404, {"error": "No API on this worker"})
            return
        if path == "/":
            self._serve_file("index.html")
            return
        if path in {"/assets/app.css", "/assets/login.css", "/assets/app.js",
                    "/assets/ui.js", "/assets/reports.js", "/assets/operations.js"}:
            self._serve_file(path.rsplit("/", 1)[-1])
            return
        if path == "/health":
            self._send_json(200, {"status": "ok", "reviewer": self.service.reviewer.name,
                                  "auth_required": self.settings.auth_required,
                                  "runtime": self.service.harness.name,
                                  "queue": self.service.queue.backend,
                                  "llm_provider": self.service.llm_config.get("provider", "local"),
                                  "llm_model": self.service.llm_config.get("model", ""),
                                  "run_mode": self.service.mode_info(),
                                  "taxonomy": public_taxonomy()})
            return
        if path == "/github/setup":
            # A browser redirect is not proof of account ownership. Routing is operator-managed.
            try:
                installation_id = int(query.get("installation_id", [""])[0])
            except ValueError:
                installation_id = None
            if not valid_installation(installation_id):
                self._send_json(400, {"error": "invalid installation_id"})
                return
            self._send_bytes(302, "text/plain", b"", location="/")
            return
        principal = self._authenticate_or_send("read")
        if principal is None:
            return
        if path in ("/v1/cases", "/v1/labels"):
            permission = "review" if path == "/v1/cases" else "manage"
            if not principal.can(permission):
                self._send_json(403, {"error": "permission denied"})
                return
            task_id = query.get("task_id", [None])[0]
            inbox = self.service.store.inbox
            if path == "/v1/cases":
                items = inbox.list_cases(principal.tenant_id, task_id, active=query.get("active") == ["true"])
                self._send_json(200, {"cases": items})
            else:
                labels = inbox.labels(principal.tenant_id, task_id, pending=query.get("pending") == ["true"])
                self._send_json(200, {"labels": labels})
            return
        if path == "/metrics":
            stats = self.service.operations(principal.tenant_id)
            usage = stats["usage"]
            values = {key: stats[key] for key in (
                "queued", "oldest_queue_seconds", "running", "pending_publications",
                "pending_github_updates", "awaiting_receipts", "oldest_publication_seconds",
                "published_window", "failed_publications_window", "uncertain_window", "degraded_rate",
            )}
            values.update(model_calls_window=usage["calls"], unknown_usage_window=usage["unknown"],
                          model_retries_window=usage["retries"], model_failures_window=usage["failed"],
                          model_unbilled_window=usage["unbilled"], active_alert_count=len(stats["active_alerts"]))
            for field in ("duration_ms", "reported_usd", "estimated_usd"):
                if usage[field] is not None:
                    values[f"model_{field}_window"] = usage[field]
            gauges = "".join(
                f"# TYPE evoagent_{name} gauge\nevoagent_{name} {value}\n"
                for name, value in values.items()
            )
            self._send_text(200, metrics.prometheus() + gauges, "text/plain; version=0.0.4; charset=utf-8")
            return
        if path == "/api/dashboard":
            counts = self.service.store.inbox.counts(principal.tenant_id)
            viewer = {"username": principal.username, "role": principal.role, "tenant": principal.tenant_id,
                      "permissions": sorted(ROLE_PERMISSIONS[principal.role])}
            inbox = {"active": counts["active"] if principal.can("review") else None,
                     "pending": counts["pending"] if principal.can("manage") else None}
            self._send_json(200, {"viewer": viewer, "inbox": inbox,
                                  "stats": self.service.store.dashboard_stats(principal.tenant_id),
                                  "operations": self.service.operations(principal.tenant_id),
                                  "tasks": self.service.store.list_tasks(10, principal.tenant_id),
                                  "queue": self.service.queue.backend,
                                  "orchestrator": self.service.reviewer.name,
                                  "llm": {
                                      "enabled": bool(self.service.llm_config),
                                      "provider": self.service.llm_config.get("provider", "local"),
                                      "model": self.service.llm_config.get("model", ""),
                                  },
                                  "run_mode": self.service.mode_info(),
                                  "taxonomy": public_taxonomy()})
            return
        if path == "/api/tasks":
            self._send_json(200, {"tasks": self.service.store.list_tasks(
                self._limit(query, 50), principal.tenant_id)})
            return
        if path == "/api/skills":
            self._send_json(200, {
                "skills": self.service.list_skills(principal.tenant_id),
                "llm": {
                    "enabled": bool(self.service.llm_config),
                    "provider": self.service.llm_config.get("provider", "local"),
                    "model": self.service.llm_config.get("model", ""),
                },
            })
            return
        if path == "/api/failures":
            if not principal.can("audit"):
                self._send_json(403, {"error": "permission denied"})
                return
            self._send_json(200, {"cases": self.service.store.list_failure_cases(
                False, 100, principal.tenant_id
            )})
            return
        if path == "/api/audit":
            if not principal.can("audit"):
                self._send_json(403, {"error": "permission denied"})
                return
            self._send_json(200, {"events": self.service.store.list_audit(
                principal.tenant_id, self._limit(query, 100)
            )})
            return
        if path == "/api/alerts":
            self._send_json(200, {"alerts": self.service.store.list_alerts(principal.tenant_id)})
            return
        if path == "/api/deployments/llm-review":
            self._send_json(200, {"deployment": self.service.store.get_deployment(
                principal.tenant_id, "llm-review"
            )})
            return
        if path == "/api/deployments/llm-review/observations":
            if not principal.can("audit"):
                self._send_json(403, {"error": "permission denied"})
                return
            self._send_json(200, {"observations": self.service.releases.recent_comparisons(principal.tenant_id)})
            return
        if path == "/api/queue/dead-letters":
            if not principal.can("manage"):
                self._send_json(403, {"error": "permission denied"})
                return
            self._send_json(200, {"messages": self.service.dead_letters(
                principal.tenant_id, self._limit(query, 100)
            )})
            return
        if path == "/v1/evaluation/cases":
            split = query.get("split", ["validation"])[0]
            if split == "holdout":
                self._send_json(403, {"error": "holdout cases are not exposed through the API"})
                return
            self._send_json(200, {
                "cases": self.service.store.list_evaluation_cases(split, True, 100)
            })
            return
        if path == "/v1/evolution/runs":
            self._send_json(200, {
                "runs": self.service.store.list_evolution_runs(self._limit(query, 50))
            })
            return
        if path == "/v1/evolution/status":
            status = self.service.evolution.status()
            status["provider"] = self.service.llm_config.get("provider", "local")
            status["model"] = self.service.llm_config.get("model", "")
            self._send_json(200, status)
            return
        if path == "/v1/skill-evolution/status":
            if not principal.can("manage"):
                self._send_json(403, {"error": "permission denied"})
                return
            skill_name = query.get("skill_name", ["evolved-review"])[0]
            self._send_json(200, self.service.skill_evolution.status(
                skill_name, principal.tenant_id
            ))
            return
        if path == "/v1/skill-evolution/runs":
            if not principal.can("manage"):
                self._send_json(403, {"error": "permission denied"})
                return
            self._send_json(200, {"runs": self.service.store.list_skill_evolution_runs(
                self._limit(query, 50), principal.tenant_id
            )})
            return
        match = SKILL_ARTIFACT_VERSIONS.match(path)
        if match:
            if not principal.can("manage"):
                self._send_json(403, {"error": "permission denied"})
                return
            self._send_json(200, {"versions": self.service.store.list_skill_artifact_versions(
                match.group(1), principal.tenant_id
            )})
            return
        if path == "/github/install":
            if not self.settings.github_app_slug:
                self._send_json(503, {"error": "EVOAGENT_GITHUB_APP_SLUG is not configured"})
                return
            location = "https://github.com/apps/%s/installations/new" % self.settings.github_app_slug
            self._send_bytes(302, "text/plain", b"", location=location)
            return
        report_match = REPORT.match(path)
        task_match = TASK.match(path)
        feedback_match = FEEDBACK.match(path)
        if feedback_match:
            if not principal.can("review"):
                self._send_json(403, {"error": "permission denied"})
                return
            task = self.service.store.get(feedback_match.group(1), principal.tenant_id)
            if not task:
                self._send_json(404, {"error": "task not found"})
                return
            self._send_json(200, {"cases": self.service.store.list_task_failure_cases(
                feedback_match.group(1), principal.tenant_id
            )})
            return
        if report_match:
            task = self.service.store.get(report_match.group(1), principal.tenant_id)
            if not task or not task.get("report"):
                self._send_json(404, {"error": "task or report not found"})
                return
            self._send_text(200, to_markdown(task["report"]), "text/markdown; charset=utf-8")
            return
        if task_match:
            task = self.service.store.get(task_match.group(1), principal.tenant_id)
            if not task:
                self._send_json(404, {"error": "task not found"})
                return
            task["actions"] = self.service.task_actions(principal, task)
            task["check_preview"] = check_preview(task)
            task["updates"] = self.service.store.updates.for_task(task["id"], principal.tenant_id)
            publication = self.service.store.publications.get(task["id"])
            if publication is not None:
                task["publication"] = publication
            self._send_json(200, task)
            return
        self._send_json(404, {"error": "not found"})

    def _review_identity(self, principal, payload):
        keys = self.headers.get_all("Idempotency-Key", [])
        if not keys:
            return None
        if len(keys) != 1 or not re.fullmatch(r"[!-~]{1,128}", keys[0]):
            raise ValueError("expected one Idempotency-Key of 1 to 128 visible ASCII characters")
        # Only the scoped UUID and payload digest ever reach the database.
        scope = json.dumps(["diffledger:review", principal.tenant_id, principal.user_id, keys[0]])
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return str(uuid.uuid5(uuid.NAMESPACE_URL, scope)), hashlib.sha256(body).hexdigest()

    def _submit_review(self, principal, payload, query):
        requested = query.get("async", ["false"])[0].lower()
        if requested not in ("true", "false"):
            raise ValueError("async must be true or false")
        if "base_sha" in payload or "head_sha" in payload:
            if not all(isinstance(payload.get(k), str) for k in ("base_sha", "head_sha")):
                raise ValueError("base_sha and head_sha must both be 40-character hex SHAs")
        queued = (self.settings.process_role == "api" or any(self.service.dispatcher.limits.values())
                  or requested == "true")
        submit = self.service.enqueue_review if queued else self.service.create_review
        result = submit(
            payload.get("repository"), payload.get("diff"), payload.get("pull_request"),
            tenant_id=principal.tenant_id, actor=principal.username,
            request_identity=self._review_identity(principal, payload),
            mode=payload.get("mode", ""), repository_root=payload.get("repository_root", ""),
            enabled_agents=payload.get("enabled_agents"), enabled_skills=payload.get("enabled_skills"),
            base_sha=payload.get("base_sha"), head_sha=payload.get("head_sha"), sarif=payload.get("sarif"),
        )
        status = 202 if queued else 201
        if result.get("replayed"):
            status = 200 if result["state"] in ("SUCCESS", "FAILED", "CANCELLED") else 202
        self._send_json(status, result)

    def do_POST(self) -> None:
        if self.settings.process_role in ("worker", "publisher"):
            self._send_json(404, {"error": "No API on this worker"})
            return
        with self._api_errors():
            parsed_url = urllib.parse.urlparse(self.path)
            path = parsed_url.path
            query = urllib.parse.parse_qs(parsed_url.query)
            body = self._read_body()
            if path == "/v1/auth/login":
                if not self.settings.auth_required:
                    self._send_json(409, {"error": "authentication is disabled"})
                    return
                payload = self._read_json(body)
                try:
                    result = self.service.auth.login(
                        str(payload.get("username", "")), str(payload.get("password", "")),
                        str(payload.get("tenant_id", "")),
                    )
                except PermissionError as exc:
                    self._send_json(401, {"error": str(exc)})
                    return
                self._send_json(200, result)
                return
            if path == "/v1/reviews":
                self._submit_review(self._principal("review"), self._read_json(body), query)
                return
            if path == "/webhooks/github":
                event = self.headers.get("X-GitHub-Event", "")
                if event not in ("pull_request", "pull_request_review_comment"):
                    self._send_json(202, {"ignored": True, "reason": "unsupported GitHub event"})
                    return
                if not self.settings.github_webhook_secret:
                    self._send_json(503, {"error": "GitHub webhook secret is not configured"})
                    return
                if not verify_signature(self.settings.github_webhook_secret, body,
                                        self.headers.get("X-Hub-Signature-256", "")):
                    self._send_json(401, {"error": "invalid webhook signature"})
                    return
                payload = self._read_json(body)
                timestamp_source = "comment" if event == "pull_request_review_comment" else "pull_request"
                updated_at = (payload.get(timestamp_source) or {}).get("updated_at")
                if updated_at:
                    try:
                        event_time = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                    except ValueError:
                        raise ValueError("invalid pull_request.updated_at")
                    age = abs((datetime.now(timezone.utc) - event_time).total_seconds())
                    if age > self.settings.webhook_max_age_seconds:
                        self._send_json(409, {"error": "webhook is outside the replay window"})
                        return
                delivery_id = self.headers.get("X-GitHub-Delivery", "")
                digest = hashlib.sha256(body).hexdigest()
                handler = (self.service.handle_github_comment if event == "pull_request_review_comment"
                           else self.service.handle_github_pull_request)
                self._send_json(202, handler(payload, delivery_id, digest))
                return
            if path == "/v1/retention":
                principal = self._principal("manage")
                payload = self._read_json(body)
                result = self.service.retention(principal.tenant_id, principal.username,
                                                apply=payload.get("apply", False))
                self._send_json(200, result)
                return
            if match := re.fullmatch(r"/v1/tasks/([0-9a-f-]+)/export", path):
                principal = self._principal("audit")
                result = self.service.export_review(principal.tenant_id, principal.username, match[1])
                self._send_json(200, result)
                return
            match = FIX.match(path)
            if match:
                principal = self._principal("fix")
                payload = self._read_json(body)
                result = self.service.create_fix(
                    match[1], principal.tenant_id, principal.username, payload.get("finding_id"), payload.get("patch")
                )
                self._send_json(201, result)
                return
            if match := re.fullmatch(r"/v1/repairs/([a-f0-9]{32})/approve", path):
                principal = self._principal("fix")
                payload = self._read_json(body)
                result = self.service.approve_fix(
                    principal.tenant_id, principal.username, match[1], payload.get("digest"),
                    payload.get("head_sha"), payload.get("reason"),
                )
                self._send_json(200, result)
                return
            if match := re.fullmatch(r"/v1/cases/([a-f0-9]{32})/actions", path):
                principal = self._principal("review")
                payload = self._read_json(body)
                action = str(payload.get("action", ""))
                result = self.service.store.inbox.act(
                    principal.tenant_id, match[1], principal.username, action, payload.get("reason", ""),
                    payload.get("head_sha"), key=payload.get("event_key"),
                )
                self.service.store.audit(principal.tenant_id, principal.username, "case." + action,
                                         match[1], {"state": result["state"]})
                self._send_json(200, result)
                return
            if match := re.fullmatch(r"/v1/labels/([a-f0-9]{32})/decision", path):
                principal = self._principal("manage")
                payload = self._read_json(body)
                result = self.service.store.inbox.adjudicate(
                    principal.tenant_id, match[1], principal.username, payload.get("approve"),
                    payload.get("reason"),
                )
                self.service.store.audit(principal.tenant_id, principal.username, "feedback.adjudicate",
                                         match[1], {"state": result["state"]})
                self._send_json(200, result)
                return
            match = FEEDBACK.match(path)
            if match:
                principal = self._principal("review")
                payload = self._read_json(body)
                result = self.service.record_feedback(
                    match.group(1), str(payload.get("category", "")),
                    payload.get("finding") or {"finding_id": payload.get("finding_id")},
                    str(payload.get("note", "")), principal.tenant_id,
                    actor=principal.username, event_key=payload.get("event_key"),
                )
                self.service.store.audit(
                    principal.tenant_id, principal.username, "feedback.record", match.group(1),
                    {"category": result["category"]},
                )
                self._send_json(201, result)
                return
            match = CANCEL.match(path)
            if match:
                principal = self._principal("review")
                ok = self.service.cancel_task(match.group(1), principal.tenant_id)
                self.service.store.audit(
                    principal.tenant_id, principal.username, "task.cancel", match.group(1)
                )
                self._send_json(202 if ok else 404, {"cancel_requested": ok})
                return
            match = RESUME.match(path)
            if match:
                principal = self._principal("review")
                result = self.service.resume_task(match.group(1), principal.tenant_id)
                self.service.store.audit(
                    principal.tenant_id, principal.username, "task.resume", match.group(1)
                )
                self._send_json(202, result)
                return
            if path == "/v1/skills/reload":
                principal = self._principal("manage")
                self._send_json(200, {"skills": self.service.reload_skills(),
                                      "note": "New tasks now use the reloaded skill set."})
                return
            if path == "/v1/deployments/llm-review/rollback":
                principal = self._principal("manage")
                generation = self._read_json(body).get("generation")
                result = self.service.store.release_store.rollback(
                    principal.tenant_id, "llm-review", generation, actor=principal.username
                )
                self._send_json(200, result)
                return
            if path == "/v1/deployments/llm-review":
                principal = self._principal("manage")
                payload = self._read_json(body)
                result = self.service.releases.configure(
                    principal.tenant_id, "llm-review", payload, actor=principal.username
                )
                self._send_json(201, result)
                return
            if path == "/v1/queue/dead-letters/replay":
                principal = self._principal("manage")
                payload = self._read_json(body)
                ok = self.service.replay_delivery(
                    principal.tenant_id, str(payload.get("message_id", ""))
                )
                self._send_json(202 if ok else 404, {"replayed": ok})
                return
            if path == "/v1/evaluation/cases":
                self._principal("manage")
                payload = self._read_json(body)
                result = self.service.evolution.add_evaluation_case(
                    str(payload.get("name", "")),
                    str(payload.get("diff", "")),
                    payload.get("expected_findings", []),
                    str(payload.get("split", "validation")),
                    "api",
                )
                self._send_json(201, result)
                return
            if path == "/v1/evolution/auto":
                principal = self._principal("manage")
                payload = self._read_json(body)
                result = self.service.evolution.auto_propose(
                    str(payload.get("skill_name", "llm-review")), principal.tenant_id
                )
                if result["decision"] == "activated":
                    self.service.reload_skills()
                self._send_json(201, result)
                return
            if path == "/v1/evolution/propose":
                self._principal("manage")
                payload = self._read_json(body)
                result = self.service.evolution.propose(
                    str(payload.get("skill_name", "")), str(payload.get("prompt", "")),
                    float(payload["regression_score"]) if "regression_score" in payload else None,
                )
                if result["decision"] == "activated":
                    self.service.reload_skills()
                self._send_json(201, result)
                return
            if path == "/v1/skill-evolution/auto":
                principal = self._principal("manage")
                payload = self._read_json(body)
                result = self.service.skill_evolution.auto_propose(
                    str(payload.get("skill_name", "evolved-review")), principal.tenant_id
                )
                if result["decision"] == "activated":
                    self.service.reload_skills()
                self.service.store.audit(
                    principal.tenant_id, principal.username, "skill.evolution.auto",
                    str(payload.get("skill_name", "evolved-review")),
                    {"decision": result["decision"], "run_id": result.get("run_id")},
                )
                self._send_json(201, result)
                return
            if path == "/v1/skill-evolution/propose":
                principal = self._principal("manage")
                payload = self._read_json(body)
                artifact = payload.get("artifact")
                if artifact is None and "skill_md" in payload:
                    artifact = {
                        "name": str(payload.get("skill_name", "")),
                        "skill_md": payload.get("skill_md"),
                        "supporting_files": payload.get("supporting_files") or {},
                    }
                result = self.service.skill_evolution.propose(
                    str(payload.get("skill_name", "")), artifact,
                    principal.tenant_id,
                )
                if result["decision"] == "activated":
                    self.service.reload_skills()
                self.service.store.audit(
                    principal.tenant_id, principal.username, "skill.evolution.propose",
                    str(payload.get("skill_name", "")),
                    {"decision": result["decision"], "run_id": result.get("run_id")},
                )
                self._send_json(201, result)
                return
            match = SKILL_ARTIFACT_ACTIVATE.match(path)
            if match:
                principal = self._principal("manage")
                ok = self.service.skill_evolution.rollback(
                    match.group(1), int(match.group(2)), principal.tenant_id
                )
                if ok:
                    self.service.reload_skills()
                self.service.store.audit(
                    principal.tenant_id, principal.username, "skill.evolution.activate",
                    match.group(1), {"version": int(match.group(2)), "activated": ok},
                )
                self._send_json(200 if ok else 404, {"activated": ok})
                return
            match = ROLLBACK.match(path)
            if match:
                self._principal("manage")
                ok = self.service.evolution.rollback(match.group(1), int(match.group(2)))
                if ok:
                    self.service.reload_skills()
                self._send_json(200 if ok else 404, {"activated": ok})
                return
            self._send_json(404, {"error": "not found"})


def run() -> None:
    settings = Settings.from_env()
    service = ReviewService(settings)
    handler = type("ConfiguredApiHandler", (ApiHandler,), {"service": service, "settings": settings})
    server = ReviewHTTPServer((settings.host, settings.port), handler)
    print("DiffLedger dashboard: http://%s:%d" % (settings.host, settings.port))
    print("Persistence: %s | Queue: %s | Orchestrator: %s" % (
        "postgresql" if settings.database_url else "sqlite", service.queue.backend, service.reviewer.name
    ))
    # Treat a container's SIGTERM like Ctrl+C. The accept loop exits first,
    # then in-flight HTTP handlers drain before the task workers stop.
    main_thread = threading.current_thread() is threading.main_thread()
    if main_thread:
        previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        service.start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if main_thread:
            signal.signal(signal.SIGTERM, previous)
        server.server_close()
        service.close()
