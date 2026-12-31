"""Small transaction helpers for records stored in either supported database."""
from datetime import datetime, timezone
import json


class Records:
    def __init__(self, connect, placeholder="?"):
        self.connect = connect
        self.placeholder = placeholder

    def _sql(self, conn, query, args=()):
        return conn.execute(query.replace("?", self.placeholder), args)

    def write_audit(self, conn, tenant, actor, action, resource, detail):
        """Use the caller's transaction so changes and their audit record commit together."""
        value = "?::jsonb" if self.placeholder == "%s" else "?"
        self._sql(conn, f"""INSERT INTO audit_log(tenant_id,actor,action,resource,detail_json,created_at)
            VALUES (?,?,?,?,{value},?)""", (tenant, actor, action, resource, json.dumps(detail, ensure_ascii=False),
                                           datetime.now(timezone.utc).isoformat()))

    def _latest_primary_revision(self):
        # A shadow is created on completion, possibly after a newer PR revision arrived.
        shadow = ("t.input_json->>'shadow_of'" if self.placeholder == "%s" else
                  "json_extract(t.input_json,'$.shadow_of')")
        return f"{shadow} IS NULL ORDER BY t.created_at DESC,t.id DESC LIMIT 1"

    def latest_revision_input(self, conn, tenant, repository, number):
        return self._sql(conn, f"""SELECT t.input_json,t.id FROM tasks t WHERE t.tenant_id=?
            AND LOWER(t.repository)=? AND t.pull_request=? AND {self._latest_primary_revision()}""",
            (tenant, repository.lower(), number)).fetchone()

    def lock_scope(self, conn, scope):
        """Serialize a read/modify/write transaction, releasing before any external I/O."""
        if self.placeholder == "?":
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", (scope,))
