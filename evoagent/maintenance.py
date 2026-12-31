"""Explicit, offline restore operations for operator-owned backups.

Use native database snapshots. Restore only into a fresh target, never overwrite a file
or apply SQL from a PR. A checksum detects damage, it does not authenticate an archive.
"""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time

from . import schema


@contextmanager
def _connect(path=None, database_url=None):
    if database_url:
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(database_url, row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            yield conn
        return
    if not path or not Path(path).is_file():
        raise FileNotFoundError("SQLite database not found")
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def status(path=None, database_url=None):
    postgres = bool(database_url)
    with _connect(path, database_url) as conn:
        version = schema.version(conn, postgres)
        tables = schema.tables(conn, postgres)
        tasks = conn.execute("SELECT count(*) AS n FROM tasks").fetchone()["n"] if "tasks" in tables else 0
        name = conn.execute("SELECT current_schema() AS name").fetchone()["name"] if postgres else "main"
    return {"backend": "postgres" if postgres else "sqlite", "schema_version": version,
            "schema": name, "tables": len(tables), "tasks": tasks}


def _native(url, command, archive, name, *, existing_schema=False):
    from psycopg.conninfo import conninfo_to_dict
    details = conninfo_to_dict(url)
    if not re.fullmatch("[a-z_][a-z0-9_]*", name or "") or name.startswith("pg_") or name == "information_schema":
        raise ValueError("expected a single application-owned schema")
    # Never put a connection URI, credential or SQL in the child command line or returned diagnostics.
    env = {k: v for k, v in os.environ.items() if k in
           ("SYSTEMROOT", "WINDIR", "PATH", "HOME", "USERPROFILE", "TMP", "TEMP", "LANG", "LC_ALL")}
    for key, value in details.items():
        env["PG" + ("DATABASE" if key == "dbname" else key.upper())] = str(value)
    args = [command, "--no-password", "--no-owner", "--no-privileges"]
    if command == "pg_dump":
        args.extend(["--format=custom", "--schema", name, "--file", str(archive)])
    else:
        db = details.get("dbname", "")
        if not re.fullmatch("[a-zA-Z0-9_.-]+", db):
            raise ValueError("restore requires an explicit target database name")
        if existing_schema:
            # New databases normally include public. Restore its contents without recreating it.
            args.extend(["--schema", name])
        args.extend(["--single-transaction", "--exit-on-error", "--dbname", db, str(archive)])
    try:
        subprocess.run(args, check=True, capture_output=True, timeout=1800, env=env)
    except (subprocess.SubprocessError, OSError):
        raise RuntimeError(f"{command} failed. Check client availability, database access and archive format.") from None


def _checksum(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def _sqlite_check(archive):
    with _connect(archive) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchone():
            raise ValueError("SQLite integrity check failed")


def backup(directory, path=None, database_url=None):
    info = status(path, database_url)
    if info["schema_version"] != schema.VERSION:
        raise ValueError("migrate the application database before backup")
    folder = Path(directory)
    folder.mkdir(mode=0o700)
    started = datetime.now(timezone.utc).isoformat()
    if database_url:
        archive = folder / "database.dump"
        _native(database_url, "pg_dump", archive, info["schema"])
    else:
        archive = folder / "database.sqlite"
        with _connect(path) as source, closing(sqlite3.connect(archive)) as copy:
            if source.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                # Pin the WAL snapshot across page batches. Without a read
                # transaction, each concurrent commit can restart the copy.
                source.execute("BEGIN")
                source.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone()
            source.backup(copy, pages=128)
        _sqlite_check(archive)
    result = {key: info[key] for key in ("backend", "schema_version", "schema")}
    result.update(started=started, finished=datetime.now(timezone.utc).isoformat(),
                  size_bytes=archive.stat().st_size, sha256=_checksum(archive))
    with (folder / "manifest.json").open("x", encoding="utf8") as out:
        json.dump(result, out, indent=2)
    return result


def _empty_target(database_url, name):
    with _connect(database_url=database_url) as conn:
        occupied = conn.execute("""SELECT 1 FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
            WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema' LIMIT 1""").fetchone()
        if occupied:
            raise ValueError("restore requires an empty application database")
        search = conn.execute("SHOW search_path").fetchone()["search_path"]
        if name not in [part.strip().strip('"') for part in search.split(",")]:
            raise ValueError("target search path must include the backed-up schema")
        row = conn.execute("SELECT current_schema() AS name").fetchone()
        if row["name"] and row["name"] != name:
            raise ValueError("restore target has a different active schema")
        return row["name"] == name


def restore(directory, path=None, database_url=None):
    if bool(path) == bool(database_url):
        raise ValueError("specify exactly one new restore target")
    started = time.monotonic()
    folder = Path(directory)
    data = json.loads((folder / "manifest.json").read_bytes())
    if (data["schema_version"] != schema.VERSION or
            data["backend"] != ("postgres" if database_url else "sqlite")):
        raise ValueError("backup version or backend mismatch")
    archive = folder / ("database.dump" if database_url else "database.sqlite")
    if archive.stat().st_size != data["size_bytes"] or _checksum(archive) != data["sha256"]:
        raise ValueError("backup integrity check failed")
    if database_url:
        existing = _empty_target(database_url, data["schema"])
        _native(database_url, "pg_restore", archive, data["schema"], existing_schema=existing)
    else:
        _sqlite_check(archive)
        with archive.open("rb") as source, Path(path).open("xb") as target:
            shutil.copyfileobj(source, target)
    result = status(path, database_url)
    if result["schema_version"] != schema.VERSION or result["schema"] != data["schema"]:
        raise ValueError("restored schema could not be verified")
    result.update(recovery_ms=round((time.monotonic()-started)*1000, 2), snapshot_start=data["started"])
    return result


def _import_legacy_evolution(store, tenant):
    """Attribute a verified single-owner archive before any service seeds the new tables."""
    from .evolution import DEFAULT_EVALUATION_CASES

    if not re.fullmatch(r"[\w@.-]{1,128}", tenant) or tenant in (".", ".."):
        raise ValueError("invalid legacy evolution tenant")
    postgres = store.placeholder == "%s"
    with store.connect() as conn:
        schema.begin(conn, postgres=postgres)
        existing = schema.tables(conn, postgres)
        tables = ("evaluation_cases", "skill_versions", "evolution_runs")
        if not all(f"legacy_{table}" in existing for table in tables):
            raise ValueError("missing legacy evolution tables")
        tables += tuple(t for t in ("skill_artifact_versions", "skill_evolution_runs")
                        if f"legacy_{t}" in existing)
        if any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in tables):
            raise ValueError("legacy import requires empty evolution tables before service startup")
        # Keep numeric case IDs referenced by historical evaluation results.
        store._sql(conn, """INSERT INTO evaluation_cases
            (tenant_id,id,name,split,diff,expected_json,source,active,created_at)
            SELECT ?,id,name,split,diff,CAST(expected_json AS TEXT),source,active,CAST(created_at AS TEXT)
            FROM legacy_evaluation_cases""", (tenant,))
        store._sql(conn, """INSERT INTO skill_versions
            (tenant_id,skill_name,version,prompt,score,active,parent_version,created_at)
            SELECT ?,skill_name,version,prompt,score,active,parent_version,CAST(created_at AS TEXT)
            FROM legacy_skill_versions""", (tenant,))
        store._sql(conn, """INSERT INTO evolution_runs
            (tenant_id,id,skill_name,candidate_version,baseline_version,decision,candidate_score,
             baseline_score,metrics_json,created_at)
            SELECT ?,id,skill_name,candidate_version,baseline_version,decision,candidate_score,
                   baseline_score,CAST(metrics_json AS TEXT),CAST(created_at AS TEXT)
            FROM legacy_evolution_runs""", (tenant,))
        if "legacy_skill_artifact_versions" in existing:
            store._sql(conn, """INSERT INTO skill_artifact_versions
                (tenant_id,skill_name,version,artifact_json,artifact_sha256,score,active,parent_version,created_at)
                SELECT ?,skill_name,version,artifact_json,artifact_sha256,score,active,parent_version,created_at
                FROM legacy_skill_artifact_versions""", (tenant,))
        if "legacy_skill_evolution_runs" in existing:
            store._sql(conn, """INSERT INTO skill_evolution_runs
                (tenant_id,id,skill_name,candidate_version,baseline_version,decision,candidate_score,
                 baseline_score,metrics_json,created_at)
                SELECT ?,id,skill_name,candidate_version,baseline_version,decision,candidate_score,
                       baseline_score,metrics_json,created_at FROM legacy_skill_evolution_runs""", (tenant,))
        # A legacy source label alone cannot make a private case visible to other teams.
        for fixture in DEFAULT_EVALUATION_CASES:
            row = store._sql(conn, """SELECT id,expected_json FROM evaluation_cases
                WHERE source='builtin' AND active AND name=? AND split=? AND diff=?""",
                (fixture["name"], fixture.get("split", "validation"), fixture["diff"])).fetchone()
            if row and json.loads(row["expected_json"]) == fixture["expected"]:
                store._sql(conn, "UPDATE evaluation_cases SET tenant_id='' WHERE id=?", (row["id"],))
        if postgres:
            conn.execute("""SELECT setval(pg_get_serial_sequence('evaluation_cases','id'),
                COALESCE(MAX(id),1),COUNT(*)>0) FROM evaluation_cases""")
        store.write_audit(conn, tenant, "operator", "evolution.import", "legacy", {})


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect, migrate and recover the DiffLedger database.")
    actions = parser.add_subparsers(dest="command", required=True)
    actions.add_parser("status")
    actions.add_parser("migrate").add_argument(
        "--legacy-evolution-tenant", help="Import unscoped legacy evolution data owned by this one tenant"
    )
    actions.add_parser("backup").add_argument("directory")
    recovery = actions.add_parser("restore")
    recovery.add_argument("directory")
    target = recovery.add_mutually_exclusive_group(required=True)
    target.add_argument("--new-sqlite", metavar="NEW_FILE")
    target.add_argument("--new-postgres", action="store_true", help="Read EVOAGENT_RESTORE_DATABASE_URL")
    args = parser.parse_args(argv)
    path = os.environ.get("EVOAGENT_DB_PATH", "evoagent.db")
    url = os.environ.get("EVOAGENT_DATABASE_URL")
    if args.command == "restore":
        target_url = os.environ.get("EVOAGENT_RESTORE_DATABASE_URL") if args.new_postgres else None
        if args.new_postgres and not target_url:
            parser.error("EVOAGENT_RESTORE_DATABASE_URL is required")
        result = restore(args.directory, args.new_sqlite, target_url)
    elif args.command == "backup":
        result = backup(args.directory, path, url)
    else:
        if args.command == "migrate":
            from .postgres_store import create_store
            with closing(create_store(url, path)) as store:
                if args.legacy_evolution_tenant is not None:
                    _import_legacy_evolution(store, args.legacy_evolution_tenant)
        result = status(path, url)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
