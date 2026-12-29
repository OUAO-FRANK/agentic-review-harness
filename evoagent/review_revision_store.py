"""Persistence for reusable GitHub review snapshots."""
import json


class ReviewRevisionStore:
    def __init__(self, connect, placeholder="?"):
        self.connect = connect
        self.placeholder = placeholder

    def initialize(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS review_revisions (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                tenant_id TEXT NOT NULL, repository TEXT NOT NULL, pull_request INTEGER NOT NULL,
                base_sha TEXT NOT NULL, head_sha TEXT NOT NULL,
                UNIQUE (tenant_id,repository,pull_request,base_sha,head_sha)
            )
        """)

    def register(self, conn, task_id, tenant, repository, number, revision):
        params = (task_id, tenant, repository.lower(), number, *revision)
        replace = """UPDATE review_revisions SET task_id=?
            WHERE tenant_id=? AND repository=? AND pull_request=? AND base_sha=? AND head_sha=?
            AND EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=review_revisions.task_id)"""
        if conn.execute(replace.replace("?", self.placeholder), params).rowcount:
            return
        # An active binding must still cause the entire competing insert to roll back.
        sql = """INSERT INTO review_revisions(task_id,tenant_id,repository,pull_request,base_sha,head_sha)
            VALUES (?,?,?,?,?,?)"""
        conn.execute(sql.replace("?", self.placeholder), params)

    def current_id(self, tenant, repository, number, revision):
        """Expiry ends reuse. Contending deliveries derive the same replacement key."""
        import uuid
        from .review.incremental import revision_task_id
        sql = """SELECT r.task_id,e.expired FROM review_revisions r
            LEFT JOIN review_expiry e ON e.task_id=r.task_id
            WHERE r.tenant_id=? AND r.repository=? AND r.pull_request=? AND r.base_sha=? AND r.head_sha=?"""
        with self.connect() as conn:
            row = conn.execute(sql.replace("?", self.placeholder),
                               (tenant, repository.lower(), number, *revision)).fetchone()
        if not row:
            return revision_task_id(tenant, repository, number, revision)
        if row["expired"] is None:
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
