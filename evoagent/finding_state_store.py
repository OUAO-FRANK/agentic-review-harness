"""Tenant-scoped transactions for finding lifecycle state."""

import json

from .review.reconciler import FindingReconciler


class FindingStateStore:
    def __init__(self, connect, placeholder="?"):
        self.connect = connect
        self.placeholder = placeholder

    @staticmethod
    def initialize(conn):
        # Legacy rows have no owner and cannot be assigned safely to a tenant.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tenant_finding_states (
                tenant_id TEXT NOT NULL, repository TEXT NOT NULL, pull_request INTEGER NOT NULL,
                finding_id TEXT NOT NULL, state_json TEXT NOT NULL,
                PRIMARY KEY (tenant_id, repository, pull_request, finding_id)
            )
        """)

    def _execute(self, conn, sql, params):
        return conn.execute(sql.replace("?", self.placeholder), params)

    def _load(self, conn, scope):
        rows = self._execute(conn, """
            SELECT finding_id,state_json FROM tenant_finding_states
            WHERE tenant_id=? AND repository=? AND pull_request=?
        """, scope).fetchall()
        return {row["finding_id"]: json.loads(row["state_json"]) for row in rows}

    def _save(self, conn, scope, state):
        self._execute(conn, """
            INSERT INTO tenant_finding_states(tenant_id,repository,pull_request,finding_id,state_json)
            VALUES (?,?,?,?,?) ON CONFLICT(tenant_id,repository,pull_request,finding_id)
            DO UPDATE SET state_json=excluded.state_json
        """, (*scope, state["finding_id"], json.dumps(state, ensure_ascii=False)))

    def load(self, tenant_id, repository, number):
        with self.connect() as conn:
            return self._load(conn, (tenant_id, repository.lower(), number))

    def save(self, tenant_id, repository, number, state):
        with self.connect() as conn:
            scope = (tenant_id, repository.lower(), number)
            self._lock_scope(conn, scope)
            self._save(conn, scope, state)

    def reconcile(self, tenant_id, repository, number, head, findings):
        with self.connect() as conn:
            return self.reconcile_in(conn, tenant_id, repository, number, head, findings)

    def _lock_scope(self, conn, scope):
        if self.placeholder == "%s":
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (json.dumps(scope),))
        elif not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")

    def redact_in(self, conn, tenant_id, repository, number, head):
        scope = (tenant_id, repository.lower(), number)
        self._lock_scope(conn, scope)
        for state in self._load(conn, scope).values():
            if state.get("head_sha") == head:
                keep = {k: v for k, v in state.items()
                        if k in {"finding_id", "status", "reopen_count", "head_sha", "repository", "pull_request"}}
                self._save(conn, scope, keep)

    def reconcile_in(self, conn, tenant_id, repository, number, head, findings):
        scope = (tenant_id, repository.lower(), number)
        self._lock_scope(conn, scope)
        states = self._load(conn, scope)
        changes = FindingReconciler.transitions(repository, number, head, findings, states)
        for state in changes:
            self._save(conn, scope, state)
        return changes

    def record_report(self, conn, task_id, report, head):
        task = self._execute(conn, "SELECT tenant_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        report.collaboration["finding_lifecycle"] = self.reconcile_in(
            conn, task["tenant_id"], report.repository, report.pull_request, head, report.findings,
        )
