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


def insert_review(store, conn, task_id, repository, number, payload, tenant, now, *,
                  diff=None, revision=None, queued=False, idempotent=False, delivery=None, inline_seconds=None):
    """Record work, the immutable input and its dispatch intent in one transaction."""
    import json
    if delivery:
        event_id, digest = delivery
        if not store.review_revisions.bind_delivery(
            conn, event_id, tenant, "pull_request", digest, now, task_id,
        ):
            return False
    placeholder = store.dispatch.placeholder
    value = "?::jsonb" if placeholder == "%s" else "?"
    can_replay = revision or idempotent or "request_digest" in payload
    conflict = " ON CONFLICT(id) DO NOTHING" if can_replay else ""
    query = f"""INSERT INTO tasks(id,state,repository,pull_request,input_json,
        created_at,updated_at,tenant_id,cancel_requested)
        VALUES (?,'PENDING',?,?,{value},?,?,?,FALSE)""" + conflict
    created = conn.execute(query.replace("?", placeholder),
                           (task_id, repository, number, json.dumps(payload), now, now, tenant))
    if not created.rowcount:
        return False
    if diff is not None:
        write_task_payload(conn, task_id, diff, now, placeholder)
    if queued or inline_seconds is not None:
        store.dispatch.register(conn, task_id, tenant, repository, payload.get("capacity"),
                                inline_seconds=inline_seconds)
    if revision:
        store.review_revisions.register(conn, task_id, tenant, repository, number, revision)
    if actor := payload.get("requested_by"):
        store.write_audit(conn, tenant, actor, "review.create", repository,
                          {"task_id": task_id, "async": queued, "mode": payload["mode"]})
    return True


def stage_review(store, conn, task_id, report, now):
    """A shadow is replay-only. Create it atomically and fence human-facing effects here."""
    import json
    placeholder = store.dispatch.placeholder
    row = conn.execute("SELECT tenant_id,input_json FROM tasks WHERE id="+placeholder, (task_id,)).fetchone()
    options = row["input_json"]
    if isinstance(options, str):
        options = json.loads(options)
    if options.get("shadow_of"):
        return False
    if options.get("shadow_task_id"):
        body = conn.execute("SELECT diff FROM task_payloads WHERE task_id="+placeholder, (task_id,)).fetchone()
        if not body:
            raise ValueError("shadow review requires a captured input")
        shadow = {k: v for k, v in options.items() if k not in (
            "shadow_task_id", "shadow_release", "github_issue_url", "diff_url", "release", "requested_by",
        )}
        shadow.update(options["shadow_release"], source="shadow", release_lane="shadow",
                      shadow_of=task_id, shadow=False)
        insert_review(store, conn, options["shadow_task_id"], report.repository, report.pull_request,
                      shadow, row["tenant_id"], now, diff=body["diff"], queued=True, idempotent=True)
    store.inbox.collect(conn, task_id, report)
    return True
