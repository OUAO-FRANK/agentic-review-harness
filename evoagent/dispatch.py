"""Durable review delivery. The database owns a run, the queue only wakes a worker."""

import json
import logging
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from .records import Records

log = logging.getLogger(__name__)
_owner = ContextVar("review_execution", default=None)
# Queued leases increment the generation before every delivery and claim.
# Generation zero belongs only to the HTTP request that created the row.
INLINE_GENERATION = 0


def current_execution():
    return _owner.get()


class ObsoleteExecution(RuntimeError):
    """A newer execution owns the task. Do not retry or record this outcome."""


class DispatchStore(Records):

    @staticmethod
    def initialize(conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS review_dispatch (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                tenant_id TEXT NOT NULL, repository TEXT NOT NULL,
                status TEXT NOT NULL, generation BIGINT NOT NULL DEFAULT 0,
                deliveries INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                created DOUBLE PRECISION NOT NULL, due DOUBLE PRECISION NOT NULL,
                started DOUBLE PRECISION, last_error TEXT,
                dispatched DOUBLE PRECISION, first_sent DOUBLE PRECISION
            )
        """)
        conn.execute("""CREATE TABLE IF NOT EXISTS review_capacity (
            quota_task TEXT PRIMARY KEY REFERENCES review_dispatch(task_id),
            tenant_slots INTEGER, repo_slots INTEGER, tenant_rate INTEGER, repo_rate INTEGER
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_review_due ON review_dispatch(status,due)")
        # Poll only outstanding work. Tenant fairness also needs the latest
        # dispatch across completed jobs, even with months of history.
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_review_open ON review_dispatch(due,task_id)
            WHERE status NOT IN ('done','dead')""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_review_last ON review_dispatch(tenant_id,dispatched)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_review_capacity ON review_dispatch(tenant_id,status,repository)")

    def register(self, conn, task_id, tenant_id, repository, capacity=None, *, inline_seconds=None):
        now = time.time()
        if inline_seconds is None:
            self._sql(conn, """INSERT INTO review_dispatch(task_id,tenant_id,repository,status,created,due)
                        VALUES (?,?,?,'ready',?,?)""", (task_id, tenant_id, repository.lower(), now, now))
        else:
            self._sql(conn, """INSERT INTO review_dispatch(
                        task_id,tenant_id,repository,status,created,due,started,attempts,generation)
                        VALUES (?,?,?,'running',?,?,?,1,?)""",
                      (task_id, tenant_id, repository.lower(), now, now + inline_seconds, now, INLINE_GENERATION))

        if capacity:
            self._sql(conn, """INSERT INTO review_capacity
                (quota_task,tenant_slots,repo_slots,tenant_rate,repo_rate) VALUES (?,?,?,?,?)""",
                (task_id, capacity.get("tenant_concurrency"), capacity.get("repository_concurrency"),
                 capacity.get("reviews_per_minute"), capacity.get("repository_reviews_per_minute")))

    def probe(self):
        with self.connect() as conn:
            conn.execute("SELECT task_id FROM review_dispatch LIMIT 1").fetchone()

    def stats(self, tenant, window_seconds):
        now = time.time()
        since = now - window_seconds
        cutoff = datetime.fromtimestamp(since, UTC).isoformat()
        with self.connect() as conn:
            tasks = self._sql(conn, """SELECT state,COUNT(*) AS n FROM tasks WHERE tenant_id=?
                AND state IN ('SUCCESS','FAILED') AND updated_at>=? GROUP BY state""",
                (tenant, cutoff)).fetchall()
            jobs = self._sql(conn, """SELECT status,COUNT(*) AS n,MIN(created) AS oldest
                FROM review_dispatch WHERE tenant_id=? AND status IN ('ready','sending','sent','running')
                GROUP BY status""", (tenant,)).fetchall()
            # Limit the candidate set before looking up the owning tenant. A
            # legacy row may lack a finish time even when it is already closed.
            delivery = self._sql(conn, """WITH items AS (
                SELECT 'review' AS kind,p.status,p.created_at,p.finished
                FROM publication_outbox p
                WHERE ((p.finished IS NULL AND p.status IN ('PENDING','LEASED','SENDING')) OR p.finished>=?)
                    AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=p.task_id AND t.tenant_id=?)
                UNION ALL
                SELECT 'update',UPPER(status),created_at,finished FROM github_updates
                WHERE tenant_id=? AND finished IS NULL AND status IN ('queued','leased','sending')
                UNION ALL
                SELECT 'update',UPPER(status),created_at,finished FROM github_updates
                WHERE tenant_id=? AND finished>=?
            ) SELECT
                COUNT(CASE WHEN finished IS NULL AND kind='review' THEN 1 END) AS reviews,
                COUNT(CASE WHEN finished IS NULL AND kind='update' THEN 1 END) AS updates,
                COUNT(CASE WHEN status='SENDING' THEN 1 END) AS sending,
                MIN(CASE WHEN finished IS NULL THEN created_at END) AS oldest,
                COUNT(CASE WHEN status='PUBLISHED' THEN 1 END) AS published,
                COUNT(CASE WHEN status='FAILED' THEN 1 END) AS failed,
                COUNT(CASE WHEN status='UNCERTAIN' THEN 1 END) AS uncertain
                FROM items""", (since, tenant, tenant, tenant, since)).fetchone()
        pending = [j for j in jobs if j["status"] != "running"]
        oldest = datetime.fromisoformat(delivery["oldest"]).timestamp() if delivery["oldest"] else now
        return {
            "tasks_total": sum(t["n"] for t in tasks),
            "tasks_failed": sum(t["n"] for t in tasks if t["state"] == "FAILED"),
            "queued": sum(j["n"] for j in pending),
            "oldest_queue_seconds": max(0, now - min((j["oldest"] for j in pending), default=now)),
            "running": sum(j["n"] for j in jobs if j["status"] == "running"),
            "pending_publications": delivery["reviews"],
            "pending_github_updates": delivery["updates"],
            "oldest_publication_seconds": max(0, now - oldest),
            "awaiting_receipts": delivery["sending"],
            "published_window": delivery["published"],
            "failed_publications_window": delivery["failed"],
            "uncertain_window": delivery["uncertain"],
            "window_seconds": window_seconds,
        }

    def get(self, task_id):
        with self.connect() as conn:
            row = self._sql(conn, "SELECT * FROM review_dispatch WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def requeue(self, task_id, tenant_id, *, dead_only=False):
        """Commit the operator's intent even when there is no free slot yet."""
        now = time.time()
        condition = "status='dead' AND generation>0" if dead_only else (
            "status!='done' AND (status!='running' OR due<=?)"
        )
        args = (now, task_id, tenant_id) if dead_only else (now, task_id, tenant_id, now)
        with self.connect() as conn:
            # Retention cannot erase the input between this check and the reset.
            self.lock_scope(conn, "retention:" + tenant_id)
            changed = self._sql(conn, f"""UPDATE review_dispatch
                SET status='ready',due=?,generation=generation+1,attempts=0,last_error=NULL
                WHERE task_id=? AND tenant_id=? AND {condition}
                AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=review_dispatch.task_id
                    AND NOT t.cancel_requested AND t.state NOT IN ('SUCCESS','CANCELLED'))
                AND NOT EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=review_dispatch.task_id)""",
                args).rowcount
            if not changed:
                return False
            self._sql(conn, """UPDATE tasks SET state='PENDING',error=NULL,updated_at=?
                WHERE id=? AND tenant_id=?""",
                (datetime.fromtimestamp(now, UTC).isoformat(), task_id, tenant_id))
            return True

    def reserve(self, seconds, *, task_id=None, now=None,
                tenant_limit=0, repository_limit=0, per_minute=0, scoped=False):
        """Lease before queue I/O. A lost queue receipt is recoverable after the lease."""
        now = time.time() if now is None else now
        due = "status NOT IN ('done','dead') AND due <= ?"
        condition = due
        args = [now]
        if task_id:
            condition += " AND task_id=?"
            args.append(task_id)
        # Count slots before handing work to the broker. Shared limits are enforced
        # in the short reservation transaction, never across network calls.
        limits = tenant_limit or repository_limit or per_minute or scoped
        join = ""
        if scoped:
            join = " LEFT JOIN review_capacity q ON q.quota_task=d.task_id"
            for prefix, scope in (("tenant", ""), ("repo", "AND a.repository=d.repository")):
                condition += f""" AND (q.{prefix}_slots IS NULL OR (SELECT COUNT(*) FROM review_dispatch a
                    WHERE a.tenant_id=d.tenant_id {scope} AND a.task_id<>d.task_id
                    AND a.status IN ('running','sending','sent') AND a.due>?) < q.{prefix}_slots)
                    AND (q.{prefix}_rate IS NULL OR first_sent IS NOT NULL OR
                        (SELECT COUNT(*) FROM review_dispatch a WHERE a.tenant_id=d.tenant_id {scope}
                         AND a.first_sent>?) < q.{prefix}_rate)"""
                args.extend((now, now - 60))
        for limit, scope in ((tenant_limit, ""), (repository_limit, "AND a.repository=d.repository")):
            if limit:
                condition += f""" AND (SELECT COUNT(*) FROM review_dispatch a
                    WHERE a.tenant_id=d.tenant_id {scope} AND a.task_id<>d.task_id
                    AND a.status IN ('running','sending','sent') AND a.due>?) < ?"""
                args.extend((now, limit))
        if per_minute:
            condition += """ AND (first_sent IS NOT NULL OR (SELECT COUNT(*) FROM review_dispatch a
                       WHERE a.tenant_id=d.tenant_id AND a.first_sent>?) < ?)"""
            args.extend((now - 60, per_minute))
        order = "due, task_id"
        if not task_id:
            order = """COALESCE((SELECT MAX(a.dispatched) FROM review_dispatch a
                       WHERE a.tenant_id=d.tenant_id),0), due, task_id"""
        with self.connect() as conn:
            if self.placeholder == "?":
                # Keep idle reconciliation read-only. Recheck eligibility under
                # the writer lock because another process may claim it first.
                if not task_id and not conn.execute(
                    f"SELECT 1 FROM review_dispatch WHERE {due} LIMIT 1", (now,)
                ).fetchone():
                    return None
                conn.execute("BEGIN IMMEDIATE")
            elif limits:
                conn.execute("SELECT pg_advisory_xact_lock(2147483017)")
            lock = "" if self.placeholder == "?" else " FOR UPDATE OF d SKIP LOCKED"
            row = self._sql(conn, f"""SELECT d.* FROM review_dispatch d{join} WHERE {condition}
                ORDER BY {order} LIMIT 1{lock}""", args).fetchone()
            if not row:
                return None
            self._sql(conn, """UPDATE review_dispatch SET status='sending', due=?,
                       dispatched=?, first_sent=COALESCE(first_sent,?),
                       generation=generation+1, deliveries=deliveries+1 WHERE task_id=?""",
                      (now + seconds, now, now, row["task_id"]))
            return dict(dict(row), generation=row["generation"] + 1, status="sending",
                        deliveries=row["deliveries"] + 1, due=now + seconds)

    def acquire(self, task_id, tenant_id, seconds, *, now=None, require_reservation=False, generation=None):
        now = time.time() if now is None else now
        args = [now + seconds, now, task_id, tenant_id, now]
        if generation is not None or require_reservation:
            condition = "status IN ('sending','sent') AND due>?"
            if generation is not None:
                condition += " AND generation=?"
                args.append(generation)
        else:
            # Legacy unversioned queue entries still need an atomic claim.
            condition = "status NOT IN ('done','dead') AND (status!='running' OR due<=?)"
        with self.connect() as conn:
            row = self._sql(conn, f"""UPDATE review_dispatch SET status='running',
                generation=generation+1, due=?, started=?, attempts=attempts+1
                WHERE task_id=? AND tenant_id=? AND {condition} RETURNING *""", args).fetchone()
            return dict(row) if row else None

    def request_cancel(self, task_id, tenant, timestamp):
        """Invalidate queued work immediately. Synchronous runs cancel cooperatively."""
        scope = "" if tenant is None else " AND tenant_id=?"
        params = (task_id,) if tenant is None else (task_id, tenant)
        with self.connect() as conn:
            # Lock in the same order as completion, including when a worker is running.
            queued = self._sql(conn, f"""UPDATE review_dispatch SET status='done',generation=generation+1
                WHERE task_id=?{scope} AND status NOT IN ('done','dead')""", params).rowcount
            state = ",state='CANCELLED'" if queued else ""
            changed = self._sql(conn, f"""UPDATE tasks SET cancel_requested=TRUE,updated_at=?{state}
                WHERE id=?{scope} AND NOT cancel_requested
                AND state NOT IN ('SUCCESS','CANCELLED')""", (timestamp, *params)).rowcount
            if queued and changed:
                self._sql(conn, """INSERT INTO trace_events(task_id,step,state,message,created_at)
                    SELECT ?,COALESCE(MAX(step),0)+1,'CANCELLED','Review cancelled',?
                    FROM trace_events WHERE task_id=?""", (task_id, timestamp, task_id))
            return bool(changed)

    def _change(self, job, previous, status, seconds, error=None):
        with self.connect() as conn:
            return bool(self._sql(conn, """UPDATE review_dispatch SET due=?,status=?,last_error=?
                WHERE task_id=? AND generation=? AND status=?""",
                (time.time() + seconds, status, error, job["task_id"], job["generation"], previous)).rowcount)

    def sent(self, job, seconds):
        return self._change(job, "sending", "sent", seconds)

    def unavailable(self, job, error):
        return self._change(job, "sending", "ready", min(2 ** min(job["deliveries"], 6), 60), error[:300])

    def renew(self, job, seconds):
        return self._change(job, "running", "running", seconds)

    def abandon(self, job, seconds):
        # The queue schedules its own retry. If it disappears, the dispatcher takes over.
        return self._change(job, "running", "sent", seconds)

    @contextmanager
    def executing(self, job):
        token = _owner.set((job["task_id"], job["generation"]))
        try:
            yield
        finally:
            _owner.reset(token)

    def write_checkpoints(self, conn, task_id, checkpoints, attempt, error, now):
        """Commit related snapshots under one lease check and database transaction."""
        self.guard(conn, task_id)
        state_value = "?::jsonb" if self.placeholder == "%s" else "?"
        query = f"""INSERT INTO checkpoints(task_id,node,status,attempt,state_json,error,updated_at)
            VALUES (?,?,?,?,{state_value},?,?) ON CONFLICT(task_id,node) DO UPDATE SET
            status=excluded.status,attempt=excluded.attempt,state_json=excluded.state_json,
            error=excluded.error,updated_at=excluded.updated_at"""
        for node, state, status in checkpoints:
            self._sql(conn, query, (
                task_id, node, status, attempt, json.dumps(state, ensure_ascii=False),
                error[:2000] or None, now,
            ))

    def guard(self, conn, task_id, *, finish=False, failed=False):
        """Lock and validate ownership inside the same transaction as every durable write."""
        owner = _owner.get()
        if owner is None:
            return
        if owner[0] != task_id:
            raise ObsoleteExecution("Execution does not own this task")
        # A conditional write takes a row lock in PostgreSQL and a write lock in SQLite.
        status = "done" if finish else "running"
        # An explicit synchronous error has already been returned to its caller.
        # Keep it resumable without scheduling a second, background execution.
        if failed and owner[1] == INLINE_GENERATION:
            status = "dead"
        changed = self._sql(conn, """UPDATE review_dispatch SET status=?
            WHERE task_id=? AND generation=? AND status='running'""", (status, *owner))
        if not changed.rowcount:
            raise ObsoleteExecution("Execution superseded by another worker")

    def dead(self, task_id, generation, tenant_id, error="Delivery failed"):
        """Fence late callbacks and commit the failed task, trace and dead letter together."""
        now = time.time()
        timestamp = datetime.fromtimestamp(now, UTC).isoformat()
        error = error[:2000]
        with self.connect() as conn:
            if generation is None:
                # Older producers had no dispatch row. Never take over a versioned run.
                changed = self._sql(conn, """INSERT INTO review_dispatch
                    (task_id,tenant_id,repository,status,generation,attempts,created,due,last_error)
                    SELECT id,tenant_id,LOWER(repository),'dead',1,1,?,?,? FROM tasks
                    WHERE id=? AND tenant_id=? AND state NOT IN ('SUCCESS','CANCELLED') AND NOT cancel_requested
                    AND NOT EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=tasks.id)
                    ON CONFLICT(task_id) DO NOTHING""", (now, now, error, task_id, tenant_id))
            else:
                changed = self._sql(conn, """UPDATE review_dispatch SET status='dead',due=?,last_error=?
                    WHERE task_id=? AND tenant_id=? AND generation=? AND status='sent'""",
                    (now, error, task_id, tenant_id, generation))
            if not changed.rowcount:
                return False
            failed = self._sql(conn, """UPDATE tasks SET state='FAILED',error=?,updated_at=?
                WHERE id=? AND tenant_id=? AND state NOT IN ('FAILED','SUCCESS','CANCELLED')""",
                (error, timestamp, task_id, tenant_id))
            if failed.rowcount:
                self._sql(conn, """INSERT INTO trace_events(task_id,step,state,message,created_at)
                    SELECT ?,COALESCE(MAX(step),0)+1,'FAILED',?,? FROM trace_events WHERE task_id=?""",
                    (task_id, "Task entered the dead-letter queue: " + error, timestamp, task_id))
            self._sql(conn, """INSERT INTO alerts
                (tenant_id,alert_key,severity,message,created_at,updated_at)
                VALUES (?,?,'critical',?,?,?) ON CONFLICT DO NOTHING""",
                (tenant_id, "dlq:" + task_id, f"Task {task_id} entered the dead-letter queue: {error}"[:1000],
                 timestamp, timestamp))
            return True

    def dead_letters(self, tenant_id, limit):
        with self.connect() as conn:
            rows = self._sql(conn, """SELECT d.task_id,d.generation,d.attempts,d.created,d.due,
                COALESCE(d.last_error,t.error) AS error FROM review_dispatch d JOIN tasks t ON t.id=d.task_id
                WHERE d.tenant_id=? AND d.status='dead' AND d.generation>0 AND NOT t.cancel_requested
                AND NOT EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=d.task_id)
                ORDER BY d.due DESC,d.task_id LIMIT ?""", (tenant_id, max(1, min(limit, 500)))).fetchall()
        return [{"message_id": row["task_id"], "attempt": row["attempts"], "error": row["error"],
                 "submitted_at": row["created"], "failed_at": row["due"],
                 "payload": {"task_id": row["task_id"], "tenant_id": tenant_id,
                             "execution_generation": row["generation"]}} for row in rows]


class Dispatcher:
    """Dispatch committed work and periodically reconcile abandoned deliveries."""

    def __init__(self, store, queue, lease_seconds, **limits):
        self.limits = limits
        self.store = store
        self.queue = queue
        self.lease = lease_seconds
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None

    def send(self, task_id=None):
        job = self.store.reserve(self.lease, task_id=task_id, **self.limits)
        if not job:
            return False
        payload = {"task_id": job["task_id"], "tenant_id": job["tenant_id"],
                   "execution_generation": job["generation"]}
        if job["attempts"]:
            payload["execution_attempts"] = job["attempts"]
        try:
            self.queue.submit(payload, message_id=job["task_id"])
        except Exception as exc:
            self.store.unavailable(job, type(exc).__name__)
            raise
        self.store.sent(job, self.lease)
        return True

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="review-dispatch", daemon=True)
            self.thread.start()

    def _run(self):
        while True:
            # Clear before checking the database so a concurrent completion
            # cannot be lost between the reservation attempt and the wait.
            self.wake.clear()
            if self.stop.is_set():
                return
            try:
                if self.send():
                    continue
            except Exception:
                log.exception("Review dispatch failed, intent retained")
            self.wake.wait(1)

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join()

    @contextmanager
    def running(self, job):
        finished = threading.Event()

        def heartbeat():
            while not finished.wait(self.lease / 3):
                try:
                    if not self.store.renew(job, self.lease):
                        return
                except Exception:
                    log.exception("Could not renew review %s", job["task_id"])

        thread = threading.Thread(target=heartbeat, daemon=True, name="review-lease")
        thread.start()
        try:
            with self.store.executing(job):
                yield
        finally:
            finished.set()
            thread.join()
            if any(self.limits.values()):
                self.wake.set()
