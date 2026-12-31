"""Persistence for reusable GitHub review snapshots."""
import json

from .records import Records


class ReviewRevisionStore(Records):

    @staticmethod
    def initialize(conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS review_revisions (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                tenant_id TEXT NOT NULL, repository TEXT NOT NULL, pull_request INTEGER NOT NULL,
                base_sha TEXT NOT NULL, head_sha TEXT NOT NULL,
                UNIQUE (tenant_id,repository,pull_request,base_sha,head_sha)
            )
        """)

    def bind_delivery(self, conn, delivery_id, tenant, event_type, digest, received, task_id=None):
        """Bind the webhook in the task transaction, ahead of any broker I/O."""
        if not delivery_id:
            raise ValueError("X-GitHub-Delivery is required")
        created = self._sql(conn, """INSERT INTO webhook_deliveries
            (delivery_id,tenant_id,event_type,payload_sha256,received_at,task_id)
            VALUES (?,?,?,?,?,?) ON CONFLICT(delivery_id) DO NOTHING""",
            (delivery_id, tenant, event_type, digest, received, task_id))
        if created.rowcount:
            return True
        row = self._sql(conn, """SELECT tenant_id,event_type,payload_sha256,task_id
            FROM webhook_deliveries WHERE delivery_id=?""", (delivery_id,)).fetchone()
        if (row["tenant_id"], row["event_type"], row["payload_sha256"]) != (tenant, event_type, digest):
            raise ValueError("delivery id was already used with a different payload or tenant")
        if row["task_id"] or not task_id:
            return False
        # Legacy services claimed the delivery before creating any task.
        return bool(self._sql(conn, """UPDATE webhook_deliveries SET task_id=?
            WHERE delivery_id=? AND task_id IS NULL""", (task_id, delivery_id)).rowcount)

    def register(self, conn, task_id, tenant, repository, number, revision):
        params = (task_id, tenant, repository.lower(), number, *revision)
        replace = """UPDATE review_revisions SET task_id=?
            WHERE tenant_id=? AND repository=? AND pull_request=? AND base_sha=? AND head_sha=?
            AND (EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=review_revisions.task_id)
                 OR EXISTS (SELECT 1 FROM tasks t WHERE t.id=review_revisions.task_id AND t.state='CANCELLED'))"""
        if conn.execute(replace.replace("?", self.placeholder), params).rowcount:
            return
        # An active binding must still cause the entire competing insert to roll back.
        sql = """INSERT INTO review_revisions(task_id,tenant_id,repository,pull_request,base_sha,head_sha)
            VALUES (?,?,?,?,?,?)"""
        conn.execute(sql.replace("?", self.placeholder), params)

    def current_id(self, tenant, repository, number, revision):
        """Expiry or cancellation ends reuse. Concurrent deliveries share one replacement key."""
        import uuid
        from .review.incremental import revision_task_id
        sql = """SELECT r.task_id,e.expired,t.state FROM review_revisions r
            JOIN tasks t ON t.id=r.task_id
            LEFT JOIN review_expiry e ON e.task_id=r.task_id
            WHERE r.tenant_id=? AND r.repository=? AND r.pull_request=? AND r.base_sha=? AND r.head_sha=?"""
        with self.connect() as conn:
            row = conn.execute(sql.replace("?", self.placeholder),
                               (tenant, repository.lower(), number, *revision)).fetchone()
        if not row:
            return revision_task_id(tenant, repository, number, revision)
        if row["expired"] is None and row["state"] != "CANCELLED":
            return row["task_id"]
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "diffledger:renew:" + row["task_id"]))

    def previous_head(self, tenant, repository, number, revision, options):
        sql = """
            SELECT revisions.head_sha,tasks.input_json FROM review_revisions AS revisions
            JOIN tasks ON tasks.id=revisions.task_id
            JOIN review_outcomes o ON o.task_id=tasks.id AND o.coverage IN ('complete','empty')
            WHERE revisions.tenant_id=? AND revisions.repository=? AND revisions.pull_request=?
                AND revisions.base_sha=? AND revisions.head_sha<>?
                AND tasks.state='SUCCESS' AND tasks.report_json IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=tasks.id)
            ORDER BY tasks.created_at DESC,tasks.id DESC
            LIMIT 1
        """
        with self.connect() as conn:
            row = conn.execute(
                sql.replace("?", self.placeholder), (tenant, repository.lower(), number, *revision),
            ).fetchone()
        if not row:
            return None
        previous = row["input_json"]
        if isinstance(previous, str):
            previous = json.loads(previous)
        if any(previous.get(k) != options.get(k) for k in ("policy_version", "release")):
            return None
        return row["head_sha"]
