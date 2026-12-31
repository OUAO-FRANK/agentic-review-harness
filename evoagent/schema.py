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
    ("tenant-evolution", (
        """CREATE TABLE IF NOT EXISTS evaluation_cases (
            id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL,
            split TEXT NOT NULL, diff TEXT NOT NULL, expected_json TEXT NOT NULL,
            source TEXT NOT NULL, active BOOLEAN NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(tenant_id,name))""",
        """CREATE TABLE IF NOT EXISTS skill_versions (
            id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, skill_name TEXT NOT NULL,
            version INTEGER NOT NULL, prompt TEXT NOT NULL, score DOUBLE PRECISION NOT NULL,
            active BOOLEAN NOT NULL, parent_version INTEGER, created_at TEXT NOT NULL,
            UNIQUE(tenant_id,skill_name,version))""",
        """CREATE TABLE IF NOT EXISTS evolution_runs (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, skill_name TEXT NOT NULL,
            candidate_version INTEGER NOT NULL, baseline_version INTEGER, decision TEXT NOT NULL,
            candidate_score DOUBLE PRECISION NOT NULL, baseline_score DOUBLE PRECISION NOT NULL,
            metrics_json TEXT NOT NULL, created_at TEXT NOT NULL)""",
        "CREATE INDEX idx_evolution_history ON evolution_runs(tenant_id,created_at)",
        "CREATE INDEX idx_evolution_prompt ON evolution_runs(tenant_id,skill_name,candidate_version)",
        "CREATE INDEX idx_evaluation_selection ON evaluation_cases(tenant_id,split,active,id)",
    )),
    ("review-receipts", (
        "ALTER TABLE publication_outbox ADD COLUMN receipt_checks INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE publication_outbox ADD COLUMN commit_id TEXT",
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
    previous = version(conn, postgres)
    if previous < 4:
        # Archive unowned rows before bootstrap can give them the default tenant.
        existing = tables(conn, postgres)
        for table in ("evaluation_cases", "skill_versions", "evolution_runs",
                      "skill_artifact_versions", "skill_evolution_runs"):
            if table in existing:
                columns = conn.execute(f"SELECT * FROM {table} WHERE 1=0").description
                if "tenant_id" not in {column[0] for column in columns}:
                    conn.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
    return previous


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
        if postgres and name == "tenant-evolution":
            statements = [sql.replace("id INTEGER PRIMARY KEY", "id BIGSERIAL PRIMARY KEY")
                          for sql in statements]
        for sql in statements:
            conn.execute(sql)
        conn.execute(insert, (index+1, name, datetime.now(timezone.utc).isoformat()))
