"""Tenant-scoped exports and source retention. No filesystem access or background purge."""
from datetime import datetime, timezone
import json
import time

from .finding_state_store import FindingStateStore
from .records import Records


def export_metadata(task):
    """Explicit allow-list. Never copy untrusted raw findings, prompts, tool results or paths."""
    report = task.get("report") or {}
    execution = report.get("execution", {})
    coverage = execution.get("coverage", {})
    revision = execution.get("revision", {})
    return {
        "task_id": task["id"], "repository": task["repository"], "pull_request": task["pull_request"],
        "state": task["state"], "risk": report.get("risk"), "expired": bool(execution.get("expired")),
        "policy_version": task["input"].get("policy_version"), "profile": execution.get("profile"),
        "revision": {key: revision.get(key) for key in
                     ("version", "base_sha", "head_sha", "diff_sha256", "engine")},
        "coverage": {key: coverage.get(key) for key in ("status","total","reviewed","unreviewed","excluded")},
        "usage": {key: execution.get(key) for key in
                  ("llm_calls", "total_tokens", "unknown_usage_calls", "estimated_cost_usd", "reported_cost_usd")},
        "finding_ids": execution.get("retained_ids", [f.get("gate", {}).get("finding_id")
                                                      for f in report.get("findings", [])]),
    }


class DataPolicy(Records):
    @staticmethod
    def initialize(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS review_expiry (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id), expired DOUBLE PRECISION NOT NULL,
            actor TEXT NOT NULL, policy_version TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS retention_by_tenant ON tasks(tenant_id,state,updated_at)")

    def run(self, tenant, actor, policies, *, now=None, apply=False, limit=100):
        if type(apply) is not bool:
            raise ValueError("apply must be a boolean")
        now = time.time() if now is None else now
        eligible = expired = 0
        with self.connect() as conn:
            if apply:
                self.lock_scope(conn, "retention:" + tenant)
            repositories = self._sql(conn, """SELECT DISTINCT repository FROM tasks
                WHERE tenant_id=? AND state IN ('SUCCESS','FAILED','CANCELLED')""", (tenant,)).fetchall()
            for row in repositories:
                repo = row["repository"]
                policy = policies.resolve(tenant, repo)
                days = policy.rules.get("retention_days")
                if days is None:
                    continue
                cutoff = datetime.fromtimestamp(now-days*86400, timezone.utc).isoformat()
                rows = self._sql(conn, """SELECT id,input_json,report_json,pull_request,state FROM tasks t
                    WHERE t.tenant_id=? AND t.repository=? AND t.updated_at<=?
                    AND t.state IN ('SUCCESS','FAILED','CANCELLED')
                    AND NOT EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=t.id)
                    AND NOT EXISTS (SELECT 1 FROM review_dispatch d WHERE d.task_id=t.id
                        AND d.status NOT IN ('done','dead'))
                    AND NOT EXISTS (SELECT 1 FROM publication_outbox p WHERE p.task_id=t.id
                        AND p.status IN ('PENDING','SENDING','LEASED'))
                    AND NOT EXISTS (SELECT 1 FROM github_updates u WHERE u.task_id=t.id
                        AND u.status IN ('queued','leased','sending'))
                    ORDER BY t.updated_at,t.id LIMIT ?""", (tenant, repo, cutoff, limit-eligible)).fetchall()
                eligible += len(rows)
                if apply:
                    for task in rows:
                        self._expire(conn, tenant, repo, task, actor, now, policy.version)
                        expired += 1
                if eligible >= limit:
                    break
            if apply:
                value = "?::jsonb" if self.placeholder == "%s" else "?"
                self._sql(conn, f"""INSERT INTO audit_log(tenant_id,actor,action,resource,detail_json,created_at)
                    VALUES (?,?,'retention.apply','review-data',{value},?)""",
                    (tenant, actor, json.dumps({"expired": expired}), datetime.now(timezone.utc).isoformat()))
        return {"eligible": eligible, "expired": expired, "limit": limit, "preview": not apply}

    def _expire(self, conn, tenant, repo, row, actor, now, version):
        task_id = row["id"]
        def decode(raw):
            return json.loads(raw) if isinstance(raw, str) else raw

        options = decode(row["input_json"])
        report = decode(row["report_json"]) or {}
        facts = export_metadata({"id": task_id, "input": options, "report": report, "repository": repo,
                                 "pull_request": row["pull_request"], "state": row["state"]})
        stripped = {k: options[k] for k in ("base_sha", "head_sha", "diff_sha256", "mode", "policy_version",
                                            "release_lane", "shadow_of") if k in options}
        stripped["expired"] = True
        minimal = {
            "repository": repo, "pull_request": row["pull_request"], "risk": facts["risk"],
            "summary": "Source retention period elapsed.", "reviewer": facts["revision"].get("engine"),
            "findings": [], "files_reviewed": [],
            "execution": {"expired": True, "profile": facts["profile"], "revision": facts["revision"],
                          **facts["usage"], "retained_ids": facts["finding_ids"],
                          "coverage": {**facts["coverage"], "files": [], "reasons": ["expired"]}},
        }
        value = "?::jsonb" if self.placeholder == "%s" else "?"
        self._sql(conn, "INSERT INTO review_expiry VALUES (?,?,?,?)", (task_id, now, actor, version))
        self._sql(conn, f"""UPDATE tasks SET input_json={value},report_json={value},error=NULL
            WHERE id=? AND tenant_id=?""", (json.dumps(stripped), json.dumps(minimal), task_id, tenant))
        if row["pull_request"]:
            history = FindingStateStore(self.connect, self.placeholder)
            history.redact_in(conn, tenant, repo, row["pull_request"],
                              options.get("head_sha") or options.get("diff_sha256"))
        statements = [
            "UPDATE review_repairs SET patch='',state='expired',reason=NULL,checks='{}' WHERE task_id=?",
            "UPDATE github_updates SET error=NULL WHERE task_id=?",
            "UPDATE publication_outbox SET error=NULL WHERE task_id=?",
            "UPDATE review_dispatch SET last_error=NULL WHERE task_id=?",
            "UPDATE task_payloads SET diff='' WHERE task_id=?",
            "UPDATE checkpoints SET state_json='{}',error=NULL WHERE task_id=?",
            "UPDATE agent_messages SET content_json='{}' WHERE task_id=?",
            "UPDATE trace_events SET message='expired' WHERE task_id=?",
            "UPDATE agent_memories SET content='',keywords_json='[]',metadata_json='{}',importance=0 WHERE task_id=?",
            "UPDATE failure_cases SET payload_json='{}',resolved=TRUE WHERE task_id=?",
            "UPDATE review_labels SET decision=NULL,state='expired' WHERE task_id=?",
            "UPDATE case_history SET reason='' WHERE case_id IN (SELECT id FROM review_cases WHERE task_id=?)",
            "UPDATE review_cases SET state='expired',reason='expired',detail='{}' WHERE task_id=?",
        ]
        for statement in statements:
            self._sql(conn, statement, (task_id,))
