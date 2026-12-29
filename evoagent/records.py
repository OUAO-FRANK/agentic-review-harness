"""Small transaction helpers for records stored in either supported database."""


class Records:
    def __init__(self, connect, placeholder="?"):
        self.connect = connect
        self.placeholder = placeholder

    def _sql(self, conn, query, args=()):
        return conn.execute(query.replace("?", self.placeholder), args)

    def latest_revision_input(self, conn, tenant, repository, number):
        return self._sql(conn, """SELECT input_json,id FROM tasks WHERE tenant_id=?
            AND LOWER(repository)=? AND pull_request=? ORDER BY created_at DESC,id DESC LIMIT 1""",
            (tenant, repository.lower(), number)).fetchone()

    def lock_scope(self, conn, scope):
        """Serialize a read/modify/write transaction, releasing before any external I/O."""
        if self.placeholder == "?":
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", (scope,))
