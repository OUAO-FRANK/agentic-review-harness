"""Database transactions for GitHub review delivery on both task stores."""

import json
import time
import uuid


class PublicationOutbox:
    def __init__(self, connect, placeholder="?"):
        self.connect = connect
        self.placeholder = placeholder

    def execute(self, conn, sql, params=()):
        return conn.execute(sql.replace("?", self.placeholder), params)

    def initialize(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS publication_outbox (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                repository TEXT NOT NULL, pull_request INTEGER NOT NULL,
                installation_id BIGINT, status TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0, available_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                owner TEXT, receipt TEXT, markers TEXT NOT NULL DEFAULT '[]', error TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_publication_outbox_scope
            ON publication_outbox(repository,pull_request,status,available_at)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS publication_claim_lock (id INTEGER PRIMARY KEY)
        """)
        conn.execute("INSERT INTO publication_claim_lock VALUES (1) ON CONFLICT DO NOTHING")

    def enqueue(self, conn, task_id, installation_id, created_at):
        self.execute(conn, """
            INSERT INTO publication_outbox(task_id,repository,pull_request,installation_id,created_at)
            SELECT id,LOWER(repository),pull_request,?,? FROM tasks
            WHERE id=? AND pull_request IS NOT NULL
            ON CONFLICT(task_id) DO NOTHING
        """, (installation_id, created_at, task_id))

    def claim(self, now, lease_seconds):
        owner = uuid.uuid4().hex
        with self.connect() as conn:
            # Take the database write lock only for selection and lease acquisition.
            conn.execute("UPDATE publication_claim_lock SET id=id WHERE id=1")
            row = self.execute(conn, """
                SELECT * FROM publication_outbox AS job
                WHERE available_at <= ? AND (
                    status IN ('LEASED','SENDING') OR (
                        status='PENDING' AND NOT EXISTS (
                            SELECT 1 FROM publication_outbox AS busy
                            WHERE busy.repository=job.repository AND busy.pull_request=job.pull_request
                              AND busy.status IN ('LEASED','SENDING')
                        )
                    )
                )
                ORDER BY CASE WHEN status='PENDING' THEN 1 ELSE 0 END, created_at, task_id
                LIMIT 1
            """, (now,)).fetchone()
            if row is None:
                return None
            job = dict(row)
            if job["status"] != "SENDING":
                job["status"] = "LEASED"
                job["attempts"] += 1
            else:
                job["receipt_checks"] += 1
            job["owner"] = owner
            self.execute(conn, """
                UPDATE publication_outbox SET status=?,attempts=?,receipt_checks=?,owner=?,available_at=?
                WHERE task_id=?
            """, (job["status"], job["attempts"], job["receipt_checks"], owner, now + lease_seconds, job["task_id"]))
        return job

    def uncertain(self, repository, number, commit_id, tenant):
        with self.connect() as conn:
            rows = self.execute(conn, """
                SELECT p.commit_id,t.input_json FROM publication_outbox p JOIN tasks t ON t.id=p.task_id
                WHERE p.repository=? AND p.pull_request=? AND t.tenant_id=? AND p.status='UNCERTAIN'
                  AND (p.commit_id=? OR p.commit_id IS NULL)
            """, (repository, number, tenant, commit_id))
            for row in rows:
                if row["commit_id"]:
                    return True
                # Pre-upgrade writes may only have a pinned revision on the task.
                options = row["input_json"]
                if isinstance(options, str):
                    options = json.loads(options)
                revision = options.get("github_revision")
                head = revision[1] if revision else options.get("head_sha")
                if not head or head == commit_id:
                    return True
            return False

    def begin_send(self, job, now, lease_seconds, receipt, markers, commit_id=None):
        with self.connect() as conn:
            return self.execute(conn, """
                UPDATE publication_outbox SET status='SENDING',receipt=?,markers=?,commit_id=?,available_at=?
                WHERE task_id=? AND owner=? AND status='LEASED' AND available_at>?
            """, (receipt, json.dumps(markers), commit_id, now + lease_seconds,
                  job["task_id"], job["owner"], now)).rowcount == 1

    def finish(self, job, status, available_at=0, error=None):
        finished = None if status in ("PENDING", "SENDING") else time.time()
        with self.connect() as conn:
            self.execute(conn, """
                UPDATE publication_outbox SET status=?,available_at=?,error=?,owner=NULL,finished=?
                WHERE task_id=? AND owner=?
            """, (status, available_at, error, finished, job["task_id"], job["owner"]))

    def confirmed_markers(self, repository, number, tenant):
        with self.connect() as conn:
            rows = self.execute(conn, """
                SELECT p.markers FROM publication_outbox p JOIN tasks t ON t.id=p.task_id
                WHERE p.repository=? AND p.pull_request=? AND p.status='PUBLISHED' AND t.tenant_id=?
            """, (repository, number, tenant)).fetchall()
        return {marker for row in rows for marker in json.loads(row["markers"])}

    def get(self, task_id):
        with self.connect() as conn:
            row = self.execute(conn, """
                SELECT status,attempts,error FROM publication_outbox WHERE task_id=?
            """, (task_id,)).fetchone()
        return dict(row) if row else None
