"""Reserve aggregate quota before each network attempt, including retries and resumed runs."""
from dataclasses import dataclass
from datetime import datetime, timezone
import time
import uuid

from .dispatch import ObsoleteExecution, current_execution
from .records import Records
from .runtime import RuntimeBudgetExceeded, RuntimeCancelled, TaskBudgetExceeded

NANOS = 1_000_000_000


@dataclass(frozen=True)
class RunBudget:
    store: "UsageStore"
    task: str
    tenant: str
    rules: dict
    deadline: float
    owner: tuple | None

    def remaining_seconds(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TaskBudgetExceeded("time-budget")
        return seconds

    def reserve(self, role, attempt, tokens, cost):
        self.remaining_seconds()
        return self.store.reserve(self.task, self.tenant, role, attempt, tokens, cost, self.rules, self.owner)


class UsageStore(Records):
    @staticmethod
    def initialize(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS review_usage (
            ticket TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
            tenant_id TEXT NOT NULL, repository TEXT NOT NULL, role TEXT NOT NULL,
            attempt INTEGER NOT NULL, started DOUBLE PRECISION NOT NULL, duration_ms BIGINT,
            status TEXT NOT NULL, reserved_tokens BIGINT NOT NULL, reserved_nanos BIGINT,
            used_tokens BIGINT, estimated_nanos BIGINT, reported_nanos BIGINT, error_kind TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS review_outcomes (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id), tenant_id TEXT NOT NULL,
            completed DOUBLE PRECISION NOT NULL, profile TEXT NOT NULL,
            coverage TEXT NOT NULL, findings INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS outcome_window ON review_outcomes(tenant_id,completed)")
        conn.execute("CREATE INDEX IF NOT EXISTS review_usage_run ON review_usage(task_id,started)")
        conn.execute("CREATE INDEX IF NOT EXISTS review_usage_day ON review_usage(tenant_id,started,repository)")

    def bind(self, task, tenant, rules, duration):
        return RunBudget(self, task, tenant, rules, time.monotonic() + duration, current_execution())

    def reserve(self, task_id, tenant, role, attempt, tokens, cost, rules, owner=None):
        ticket = uuid.uuid4().hex
        now = time.time()
        with self.connect() as conn:
            self.lock_scope(conn, "usage:" + tenant)
            task = self._sql(conn, """SELECT repository,cancel_requested,state FROM tasks
                WHERE tenant_id=? AND id=?""", (tenant, task_id)).fetchone()
            if not task:
                raise PermissionError("unknown review")
            if task["cancel_requested"] or task["state"] in ("CANCELLED", "SUCCESS"):
                raise RuntimeCancelled("review no longer active")
            if owner:
                lease = self._sql(conn, """SELECT generation FROM review_dispatch
                    WHERE task_id=? AND status='running'""", (task_id,)).fetchone()
                if not lease or (task_id, lease["generation"]) != owner:
                    raise ObsoleteExecution("superseded review")
            limits = [("max_cost_usd", "task", "task-cost"), ("tenant_cost_per_day", "daily", "tenant-cost"),
                      ("repository_cost_per_day", "daily_repo", "repository-cost")]
            if cost is None and any(key in rules for key, _, _ in limits):
                raise RuntimeBudgetExceeded("missing-pricing")
            midnight = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            repo = task["repository"].lower()
            usage = self._sql(conn, """SELECT
                COUNT(CASE WHEN task_id=? THEN 1 END) AS calls,
                SUM(CASE WHEN task_id=? THEN COALESCE(used_tokens,reserved_tokens) END) AS tokens,
                SUM(CASE WHEN task_id=? THEN charge END) AS task,
                SUM(CASE WHEN started>=? THEN charge END) AS daily,
                SUM(CASE WHEN started>=? AND repository=? THEN charge END) AS daily_repo,
                COUNT(CASE WHEN charge IS NULL AND task_id=? THEN 1 END) AS unpriced_task,
                COUNT(CASE WHEN charge IS NULL AND started>=? THEN 1 END) AS unpriced_daily,
                COUNT(CASE WHEN charge IS NULL AND started>=? AND repository=? THEN 1 END) AS unpriced_daily_repo
                FROM (SELECT *, COALESCE(reported_nanos,estimated_nanos,reserved_nanos) AS charge
                    FROM review_usage WHERE tenant_id=? AND (task_id=? OR started>=?)) attempts""",
                (task_id, task_id, task_id, midnight.timestamp(), midnight.timestamp(), repo,
                 task_id, midnight.timestamp(), midnight.timestamp(), repo,
                 tenant, task_id, midnight.timestamp())).fetchone()
            if usage["calls"] >= rules.get("max_calls", 32):
                raise TaskBudgetExceeded("call-budget")
            if (usage["tokens"] or 0) + tokens > rules.get("max_tokens", 256_000):
                raise RuntimeBudgetExceeded("token-budget")
            for key, column, reason in limits:
                if key not in rules:
                    continue
                if usage["unpriced_" + column]:
                    raise RuntimeBudgetExceeded("unknown-pricing")
                if (usage[column] or 0) + cost > int(rules[key] * NANOS):
                    raise RuntimeBudgetExceeded(reason + "-budget")
            self._sql(conn, """INSERT INTO review_usage
                (ticket,task_id,tenant_id,repository,role,attempt,started,status,reserved_tokens,reserved_nanos)
                VALUES (?,?,?,?,?,?,?,'reserved',?,?)""",
                (ticket, task_id, tenant, repo, role, attempt, now, tokens, cost))
        return ticket

    def settle(self, ticket, call):
        with self.connect() as conn:
            self._sql(conn, """UPDATE review_usage SET status=?,duration_ms=?,used_tokens=?,
                estimated_nanos=?,reported_nanos=?,error_kind=? WHERE ticket=? AND status='reserved'""", (
                "ok" if call.ok else "failed", call.duration_ms,
                call.input_tokens + call.output_tokens if call.usage_known else None,
                round(call.estimated_cost_usd*NANOS) if call.estimated_cost_usd is not None else None,
                round(call.reported_cost_usd*NANOS) if call.reported_cost_usd is not None else None,
                call.error_kind, ticket,
            ))

    def summary(self, task_id, tenant):
        with self.connect() as conn:
            rows = self._sql(conn, """SELECT role,attempt,status,duration_ms,used_tokens,
                reserved_tokens,reported_nanos,estimated_nanos,error_kind FROM review_usage
                WHERE task_id=? AND tenant_id=? ORDER BY started,ticket""", (task_id, tenant)).fetchall()
        return {"calls": len(rows), "unknown": sum(row["used_tokens"] is None for row in rows),
                "attempts": [dict(row) for row in rows]}

    def complete(self, conn, task_id, report):
        affected = self._sql(conn, """INSERT INTO review_outcomes
            (task_id,tenant_id,completed,profile,coverage,findings)
            SELECT id,tenant_id,?,?,?,? FROM tasks WHERE id=? AND NOT cancel_requested
            ON CONFLICT(task_id) DO UPDATE SET completed=excluded.completed,
            coverage=excluded.coverage,findings=excluded.findings""",
            (time.time(), report.execution.get("profile", "classic"),
             report.execution.get("coverage", {}).get("status", "unknown"), len(report.findings), task_id))
        if not affected.rowcount:
            raise RuntimeCancelled("review cancelled before completion")

    def window(self, tenant, since):
        with self.connect() as conn:
            row = self._sql(conn, """SELECT COUNT(*) AS calls, SUM(used_tokens) AS known_tokens,
                SUM(estimated_nanos) AS estimate, SUM(reported_nanos) AS reported,
                COUNT(*)-COUNT(used_tokens) AS unknown, COUNT(*)-COUNT(reported_nanos) AS unbilled,
                COUNT(CASE WHEN status='failed' THEN 1 END) AS failed,
                COUNT(CASE WHEN attempt>1 THEN 1 END) AS retries,
                SUM(duration_ms) AS duration_ms,COUNT(*)-COUNT(estimated_nanos) AS unestimated
                FROM review_usage WHERE tenant_id=? AND started>=?""", (tenant, since)).fetchone()
            outcomes = self._sql(conn, """SELECT COUNT(*) AS completed,
                COUNT(CASE WHEN coverage IN ('partial','excluded') THEN 1 END) AS degraded
                FROM review_outcomes WHERE tenant_id=? AND completed>=?""", (tenant, since)).fetchone()
        return {"completed": outcomes["completed"], "degraded": outcomes["degraded"],
                "calls": row["calls"], "known_tokens": row["known_tokens"] or 0, "failed": row["failed"],
                "unknown": row["unknown"], "unbilled": row["unbilled"], "unestimated": row["unestimated"],
                "retries": row["retries"],
                "duration_ms": int(row["duration_ms"]) if row["duration_ms"] is not None else None,
                "estimated_usd": float(row["estimate"])/NANOS if row["estimate"] is not None else None,
                "reported_usd": float(row["reported"])/NANOS if row["reported"] is not None else None}
