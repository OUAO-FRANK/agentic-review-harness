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
