"""Serialize startup and version both database backends in the same DDL transaction."""
from datetime import datetime, timezone


_MIGRATIONS = (
    ("baseline", ()),
    ("review-delivery", (
        "CREATE INDEX IF NOT EXISTS idx_latest_pr ON tasks"
        "(tenant_id,LOWER(repository),pull_request,created_at DESC,id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_feedback_by_task ON failure_cases(task_id)",
    )),
    ("publication-window", (
        "ALTER TABLE publication_outbox ADD COLUMN finished DOUBLE PRECISION",
        "ALTER TABLE github_updates ADD COLUMN created_at TEXT",
        "ALTER TABLE github_updates ADD COLUMN finished DOUBLE PRECISION",
        "CREATE INDEX IF NOT EXISTS idx_github_window ON github_updates(tenant_id,finished)",
        "CREATE INDEX IF NOT EXISTS idx_review_window ON publication_outbox(finished)",
    )),
)
VERSION = len(_MIGRATIONS)


def tables(conn, postgres):
    query = ("""SELECT table_name AS name FROM information_schema.tables
        WHERE table_schema=current_schema() AND table_type='BASE TABLE'""" if postgres else
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    return {row["name"] for row in conn.execute(query)}


def version(conn, postgres):
    if "schema_migrations" not in tables(conn, postgres):
        return 0
    applied = [(row["version"], row["name"]) for row in conn.execute(
        "SELECT version,name FROM schema_migrations ORDER BY version")]
    if applied and applied[-1][0] > VERSION:
        raise ValueError("database schema is newer than this application")
    expected = [(i, name) for i, (name, _) in enumerate(_MIGRATIONS[:len(applied)], 1)]
    if applied != expected:
        raise ValueError("unexpected or incomplete database migration history")
    return len(applied)


def begin(conn, *, postgres=False):
    if postgres:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('diffledger:migrate')::bigint)")
    else:
        # Python's legacy sqlite transaction handling does not begin on DDL.
        conn.execute("BEGIN IMMEDIATE")
    return version(conn, postgres)


def finish(conn, previous, *, postgres=False):
    """The existing idempotent bootstrap creates tables and upgrades unversioned columns first."""
    conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL
    )""")
    insert = "INSERT INTO schema_migrations(version,name,applied_at) VALUES (?,?,?)"
    if postgres:
        insert = insert.replace("?", "%s")
    for index in range(previous, VERSION):
        name, statements = _MIGRATIONS[index]
        for sql in statements:
            conn.execute(sql)
        conn.execute(insert, (index+1, name, datetime.now(timezone.utc).isoformat()))
