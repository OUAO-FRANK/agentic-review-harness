"""Persistence for reusable GitHub review snapshots."""

import json


class ReviewRevisionStore:
    def __init__(self, connect, placeholder="?"):
        self.connect = connect
        self.placeholder = placeholder

    def initialize(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profiled_review_revisions (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                tenant_id TEXT NOT NULL, repository TEXT NOT NULL, pull_request INTEGER NOT NULL,
                base_sha TEXT NOT NULL, head_sha TEXT NOT NULL, profile TEXT NOT NULL,
                UNIQUE (tenant_id,repository,pull_request,base_sha,head_sha,profile)
            )
        """)

    def register(self, conn, task_id, tenant, repository, number, revision):
        sql = """
            INSERT INTO profiled_review_revisions(task_id,tenant_id,repository,pull_request,base_sha,head_sha,profile)
            VALUES (?,?,?,?,?,?,?)
        """
        if len(revision) == 2:
            revision = (*revision, "")
        conn.execute(sql.replace("?", self.placeholder), (task_id, tenant, repository.lower(), number, *revision))

    def previous_head(self, tenant, repository, number, revision, *, profile=""):
        sql = """
            SELECT revisions.head_sha,tasks.report_json FROM profiled_review_revisions AS revisions
            JOIN tasks ON tasks.id=revisions.task_id
            WHERE revisions.tenant_id=? AND revisions.repository=? AND revisions.pull_request=?
                AND revisions.base_sha=? AND revisions.head_sha<>? AND revisions.profile=?
                AND tasks.state='SUCCESS' AND tasks.report_json IS NOT NULL
            ORDER BY tasks.created_at DESC,tasks.id DESC
            LIMIT 1
        """
        with self.connect() as conn:
            row = conn.execute(
                sql.replace("?", self.placeholder), (tenant, repository.lower(), number, *revision, profile),
            ).fetchone()
        if row is None:
            return None
        report = row["report_json"]
        if isinstance(report, str):
            report = json.loads(report)
        if report.get("collaboration", {}).get("quality") in {"pending", "incomplete"}:
            return None
        if profile and report.get("execution", {}).get("runtime", {}).get("profile") != profile:
            return None
        return row["head_sha"]
