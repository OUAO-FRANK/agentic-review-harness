"""Task history queries shared by SQLite and PostgreSQL."""


def initialize_task_history_indexes(conn) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_task_id ON trace_events(task_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_messages_task_id ON agent_messages(task_id, id)")


def read_task_history(conn, task_id: str, placeholder: str):
    events = conn.execute(
        "SELECT step,state,message,created_at FROM trace_events "
        f"WHERE task_id={placeholder} ORDER BY id", (task_id,),
    ).fetchall()
    messages = conn.execute(
        "SELECT sender,recipient,kind,correlation_id,content_json,created_at FROM agent_messages "
        f"WHERE task_id={placeholder} ORDER BY id", (task_id,),
    ).fetchall()
    return events, messages


def task_list(conn, placeholder, tenant, limit):
    # Keep source, prompts and report bodies out of list responses.
    where = "WHERE t.tenant_id=?" if tenant is not None else ""
    query = f"""SELECT t.id,t.state,t.repository,t.pull_request,t.error,t.created_at,t.updated_at,t.tenant_id,
        CASE WHEN e.task_id IS NULL THEN o.coverage ELSE 'expired' END AS coverage,
        o.profile,o.findings,p.status AS publication
        FROM tasks t LEFT JOIN review_outcomes o ON o.task_id=t.id
        LEFT JOIN review_expiry e ON e.task_id=t.id LEFT JOIN publication_outbox p ON p.task_id=t.id
        {where} ORDER BY t.created_at DESC,t.id DESC LIMIT ?"""
    params = [tenant] if tenant is not None else []
    rows = conn.execute(query.replace("?", placeholder), (*params, max(1, min(limit, 200)))).fetchall()
    return [_dates(dict(row)) for row in rows]


def feedback_list(conn, placeholder, tenant, task_id):
    import json
    query = """SELECT f.*,l.state AS label_status FROM failure_cases f
        JOIN tasks t ON t.id=f.task_id LEFT JOIN review_labels l ON l.failure_id=f.id AND l.task_id=t.id
        WHERE t.id=?"""
    params = [task_id]
    if tenant is not None:
        query += " AND t.tenant_id=?"
        params.append(tenant)
    rows = conn.execute((query+" ORDER BY f.id DESC").replace("?", placeholder), params).fetchall()
    result = []
    for row in rows:
        item = _dates(dict(row))
        data = item.pop("payload_json")
        item["payload"] = json.loads(data) if isinstance(data, str) else data
        result.append(item)
    return result


def _dates(item):
    for name in ("created_at", "updated_at"):
        if name in item and hasattr(item[name], "isoformat"):
            item[name] = item[name].isoformat()
    return item
