"""Durable check runs and review-thread replies alongside the review outbox."""
from datetime import datetime, timezone
import re
import time
import uuid

from .access import valid_repository
from .publication import _finding_identity
from .records import Records
from .review.incremental import matches_webhook, normalize_sha, pull_revision


def check_preview(task):
    report = task["report"] or {}
    execution = report.get("execution", {})
    scope = execution.get("coverage", {})
    revision = execution.get("revision", {})
    head = revision.get("head_sha") or task["input"].get("head_sha")
    status = scope.get("status", "unknown")
    findings = report.get("findings", [])
    if execution.get("expired"):
        status = "expired"
    elif task["state"] != "SUCCESS":
        status = "failed" if task["state"] in ("FAILED", "CANCELLED") else "waiting"
    elif status == "complete" and (scope.get("excluded") or scope.get("unreviewed")
                                   or execution.get("failed_model_calls")):
        # Coverage may be complete within policy while some PR files were skipped.
        status = "partial"
    title = f"Review {status} · {len(findings)} finding(s)"
    summary = [
        f"**{scope.get('reviewed', 0)}/{scope.get('total', 0)} files reviewed** · {status}",
        f"Revision {'unknown' if not head else head[:12]} · "
        f"DiffLedger {revision.get('version', 'unknown')} · {execution.get('profile', 'unknown')}",
        f"Unreviewed {scope.get('unreviewed', 0)}, excluded {scope.get('excluded', 0)}.",
    ]
    summary.extend(f"- {reason}" for reason in scope.get("reasons", [])[:20])
    summary.extend(f"- {row['path']} · {row['reason']}" for row in
                   [x for x in scope.get("files", []) if x["status"] != "reviewed"][:20])
    summary.extend(f"- {f['rule_id']} · {f['path']}:{f['line']} · {f['severity']}" for f in findings[:50])
    run = {"name": "DiffLedger review", "head_sha": head, "external_id": task["id"],
           "status": "in_progress" if status == "waiting" else "completed",
           "output": {"title": title, "summary": "\n\n".join(summary)[:15000]}}
    if status != "waiting":
        run["conclusion"] = ("success" if status == "complete" and not findings else
                             "failure" if status == "failed" else "neutral")
    return run


class UpdateQueue(Records):
    @staticmethod
    def initialize(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS github_updates (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, tenant_id TEXT NOT NULL, task_id TEXT REFERENCES tasks(id),
            repository TEXT NOT NULL, pull_request INTEGER NOT NULL, installation_id BIGINT,
            actor TEXT, parent_id BIGINT, event_digest TEXT, status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, due DOUBLE PRECISION NOT NULL DEFAULT 0,
            owner TEXT, error TEXT, origin_sha TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS github_update_due ON github_updates(status,due)")
        conn.execute("CREATE INDEX IF NOT EXISTS github_update_task ON github_updates(task_id)")

    def check(self, conn, task_id, installation, head):
        self._sql(conn, """INSERT INTO github_updates
            (id,kind,tenant_id,task_id,repository,pull_request,installation_id,status,origin_sha,created_at)
            SELECT ?, 'check', tenant_id,id,LOWER(repository),pull_request,?,'queued',?,?
            FROM tasks WHERE id=? AND pull_request IS NOT NULL ON CONFLICT(id) DO NOTHING""",
            ("check-" + task_id, installation, head, datetime.now(timezone.utc).isoformat(), task_id))

    def command(self, key, kind, tenant, repo, number, installation, actor, parent, digest):
        with self.connect() as conn:
            row = self._sql(conn, """INSERT INTO github_updates
                (id,kind,tenant_id,repository,pull_request,installation_id,actor,parent_id,event_digest,status,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,'queued',?) ON CONFLICT(id) DO NOTHING""",
                (key, kind, tenant, repo, number, installation, actor, parent, digest,
                 datetime.now(timezone.utc).isoformat()))
            if not row.rowcount:
                prior = self._sql(conn, "SELECT event_digest FROM github_updates WHERE id=?", (key,)).fetchone()
                if prior["event_digest"] != digest:
                    raise ValueError("comment already registered with different contents")
                return {"duplicate": True, "event_id": key}
        return {"queued": True, "event_id": key}

    def for_task(self, task_id, tenant):
        with self.connect() as conn:
            rows = self._sql(conn, """SELECT kind,status,attempts,error,parent_id,origin_sha,id
                FROM github_updates WHERE task_id=? AND tenant_id=? ORDER BY id""", (task_id, tenant))
            return [dict(row) for row in rows.fetchall()]

    def claim(self, now, seconds):
        with self.connect() as conn:
            self.lock_scope(conn, "github-updates")
            owner = uuid.uuid4().hex
            item = self._sql(conn, """SELECT * FROM github_updates
                WHERE status IN ('queued','leased','sending') AND due<=? ORDER BY due,id LIMIT 1""",
                (now,)).fetchone()
            if item is None:
                return
            status = "sending" if item["status"] == "sending" else "leased"
            self._sql(conn, """UPDATE github_updates SET owner=?,status=?,due=?,attempts=attempts+1
                WHERE id=?""", (owner, status, now + seconds, item["id"]))
            return dict(dict(item), owner=owner, status=status, attempts=item["attempts"]+1)

    def sending(self, item, task_id, sha, now):
        with self.connect() as conn:
            return self._sql(conn, """UPDATE github_updates SET status='sending',task_id=?,origin_sha=?
                WHERE id=? AND owner=? AND status='leased' AND due>?""",
                (task_id, sha, item["id"], item["owner"], now)).rowcount == 1

    def finish(self, item, status, due=0, error=None):
        finished = None if status in ("queued", "sending") else time.time()
        with self.connect() as conn:
            self._sql(conn, """UPDATE github_updates SET status=?,error=?,due=?,owner=NULL,finished=?
                WHERE id=? AND owner=?""", (status, error, due, finished, item["id"], item["owner"]))


def accept_comment(service, payload, delivery_id, digest):
    if not service.settings.auto_post_review or not service.settings.github_app_slug:
        return {"ignored": True, "reason": "review replies disabled"}
    comment = payload.get("comment") or {}
    command = re.fullmatch(r"/diffledger (explain|false-positive|recheck)", str(comment.get("body", "")).strip())
    if payload.get("action") != "created" or not command:
        return {"ignored": True}
    user = comment.get("user") or {}
    if (user.get("type") != "User" or not user.get("login")
            or comment.get("author_association") not in ("OWNER", "MEMBER", "COLLABORATOR")):
        raise PermissionError("command requires repository membership")
    repo = (payload.get("repository") or {}).get("full_name", "")
    number = (payload.get("pull_request") or {}).get("number")
    parent = comment.get("in_reply_to_id")
    if (not delivery_id or not valid_repository(repo)
            or any(type(n) is not int or n < 1 for n in (number, parent, comment.get("id")))):
        raise ValueError("expected a reply to an inline review comment")
    tenant, installation = service.github_route(payload)
    service._authorize_repository(tenant, repo)
    if not service.policies.resolve(tenant, repo).rules.get("allow_comments"):
        return {"ignored": True, "reason": "repository commands disabled"}
    key = uuid.uuid5(uuid.NAMESPACE_URL, f"comment:{tenant}:{repo.lower()}:{number}:{comment['id']}").hex
    return service.store.updates.command(key, command[1], tenant, repo.lower(), number, installation,
                                         "github:" + user["login"], parent, digest)


class UpdateDelivery:
    """An unknown POST outcome enters read-only reconciliation, never a blind resend."""

    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.queue = service.store.updates

    def run_one(self, clock, lease, attempts):
        job = self.queue.claim(clock(), lease)
        if not job:
            return False
        try:
            self._deliver(job, clock, attempts)
        except Exception as exc:
            self._retry(job, clock, attempts, type(exc).__name__)
        return True

    def _retry(self, job, clock, limit, error):
        pending = job["status"] == "sending"
        status = "sending" if pending else "queued"
        if job["attempts"] >= limit:
            status = "uncertain" if pending else "failed"
        self.queue.finish(job, status, clock() + min(60, 5*job["attempts"]), error)

    def _deliver(self, job, clock, attempts):
        repo, number = job["repository"], job["pull_request"]
        check = job["kind"] == "check"
        policy = self.service.policies.resolve(job["tenant_id"], repo)
        if not policy.rules.get("allow_checks" if check else "allow_comments"):
            return self.queue.finish(job, "skipped", error="policy disabled")
        self.service._authorize_repository(job["tenant_id"], repo)
        client = self.service.github_client_for_installation(job["installation_id"])
        marker = f"<!-- diffledger-event:{job['id']} -->"
        bot = self.service.settings.github_app_slug + "[bot]"
        if check:
            entries = client.list_check_runs(repo, job["origin_sha"])
            seen = any(row.get("external_id") == job["task_id"] and row.get("head_sha") == job["origin_sha"]
                       for row in entries)
        else:
            entries = client.list_review_comments(repo, number)
            seen = any((row.get("user") or {}).get("login") == bot
                       and row.get("in_reply_to_id") == job["parent_id"]
                       and row.get("body", "").startswith(marker) for row in entries)
        if seen:
            return self.queue.finish(job, "published")
        if job["status"] == "sending":
            return self._retry(job, clock, attempts, "no receipt visible")
        pull = client.get_pull_request(repo, number)
        refs = pull_revision(pull)
        if not refs or pull.get("state") == "closed":
            return self.queue.finish(job, "skipped", error="pull request unavailable")
        if check:
            task = self.store.get(job["task_id"], job["tenant_id"])
            if (not task or refs[1] != job["origin_sha"] or task["input"].get("policy_version") != policy.version
                    or (task["input"].get("github_revision")
                        and not matches_webhook(pull, repo, number, task["input"]["github_revision"]))):
                return self.queue.finish(job, "skipped", error="stale check")
            data = check_preview(task)
            sha = refs[1]
        else:
            binding = self._original(job, bot, entries)
            if not binding:
                return self.queue.finish(job, "skipped", error="original review not found")
            task, finding, sha = binding
            if task["input"].get("policy_version") != policy.version:
                return self.queue.finish(job, "skipped", error="policy changed")
            body = self._answer(job, task, finding, sha, refs)
            data = marker + "\n" + body
        if not self.queue.sending(job, task["id"], sha, clock()):
            return
        job["status"] = "sending"
        if check:
            client.create_check_run(repo, data)
        else:
            client.reply_to_comment(repo, number, job["parent_id"], data)
        self.queue.finish(job, "published")

    def _original(self, job, bot, comments):
        original = next((c for c in comments if c.get("id") == job["parent_id"]), None)
        if (not original or original.get("in_reply_to_id") or (original.get("user") or {}).get("login") != bot):
            return
        body = original.get("body", "")
        match = re.search(r"<!-- diffledger-run:([a-f0-9-]{32,36}) -->\s*$", body)
        sha = normalize_sha(original.get("original_commit_id") or original.get("commit_id"))
        if not match or not sha:
            return
        task = self.store.get(match[1], job["tenant_id"])
        if (not task or task["repository"].lower() != job["repository"] or task["pull_request"] != job["pull_request"]
                or not task.get("report") or task["input"].get("head_sha") != sha
                or task["input"].get("installation_id") != job["installation_id"]):
            return
        receipt = self.store.publications.get(task["id"])
        if not receipt or receipt["status"] != "PUBLISHED":
            return
        for finding in task["report"]["findings"]:
            if (body.startswith(f"<!-- agentic-review:finding:{_finding_identity(finding)} -->")
                    and finding["path"] == original.get("path")
                    and finding["line"] == (original.get("original_line") or original.get("line"))):
                return task, finding, sha

    def _answer(self, job, task, finding, sha, refs):
        if sha != refs[1] or (task["input"].get("github_revision") and tuple(task["input"]["github_revision"]) != refs):
            return f"Evidence for {sha[:12]} is outdated. Review the current revision {refs[1][:12]}."
        kind = job["kind"]
        if kind == "false-positive":
            self.service.record_feedback(task["id"], "false_positive", finding, "Reported in PR thread",
                                         job["tenant_id"], actor=job["actor"], event_key=job["id"])
            return f"False positive for {sha[:12]} recorded for human review."
        if kind == "recheck":
            new_id = self.service.request_recheck(task, refs, job["id"])
            return f"Full review {new_id} queued for {sha[:12]}."
        sources = ", ".join(finding["gate"].get("sources", [finding["source"]]))
        return (f"{finding['rule_id']} at {finding['path']}:{finding['line']} on {sha[:12]} "
                f"({sources}).\n\n{finding['explanation'][:1000]}")
