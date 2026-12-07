"""Write review diffs inside the caller's task transaction."""


def write_task_payload(conn, task_id, diff, created_at, placeholder, *, keep_existing=False) -> bool:
    conflict = (
        "DO NOTHING" if keep_existing
        else "DO UPDATE SET diff=excluded.diff,created_at=excluded.created_at"
    )
    statement = (
        "INSERT INTO task_payloads(task_id,diff,created_at) VALUES (?,?,?) "
        "ON CONFLICT(task_id) " + conflict
    )
    return bool(conn.execute(
        statement.replace("?", placeholder), (task_id, diff, created_at),
    ).rowcount)
