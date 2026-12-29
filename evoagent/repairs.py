"""Single-function Python patch previews. The service never checks out or pushes a branch."""
import ast
from datetime import datetime, timezone
import difflib
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .inbox import revision
from .patching import apply_file_patch, parse_unified_patch
from .records import Records
from .review.incremental import pull_revision
from .review.snapshot import capture


def _digest(task_id, head_sha, finding_id, policy, patch):
    payload = json.dumps([task_id, head_sha, finding_id, policy, patch], separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


class RepairStore(Records):
    @staticmethod
    def initialize(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS review_repairs (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),
            finding_id TEXT NOT NULL, head_sha TEXT NOT NULL, digest TEXT NOT NULL, policy TEXT NOT NULL,
            patch TEXT NOT NULL, state TEXT NOT NULL, author TEXT NOT NULL, reviewer TEXT,
            reason TEXT, checks TEXT NOT NULL DEFAULT '{}'
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS repair_source ON review_repairs(task_id)")

    def _read(self, conn, tenant, key):
        row = self._sql(conn, "SELECT * FROM review_repairs WHERE id=? AND tenant_id=?",
                        (key, tenant)).fetchone()
        if not row:
            raise PermissionError("repair unavailable")
        if row["state"] == "expired":
            raise ValueError("repair expired")
        return dict(dict(row), checks=json.loads(row["checks"]), written=False)

    def get(self, tenant, key):
        with self.connect() as conn:
            return self._read(conn, tenant, key)

    def _guard(self, conn, tenant, task, head):
        self.lock_scope(conn, "retention:" + tenant)
        row = self._sql(conn, """SELECT t.repository,t.pull_request,t.input_json FROM tasks t
            JOIN repository_grants g ON g.tenant_id=t.tenant_id AND g.repository=t.repository
            WHERE t.tenant_id=? AND t.id=? AND g.auto_fix AND t.state='SUCCESS'
            AND NOT EXISTS (SELECT 1 FROM review_expiry e WHERE e.task_id=t.id)""",
            (tenant, task)).fetchone()
        if not row:
            raise ValueError("repair unavailable or expired")
        latest = self.latest_revision_input(conn, tenant, row["repository"], row["pull_request"])
        for item in (row, latest):
            raw = item["input_json"] if item else {}
            if revision(json.loads(raw) if isinstance(raw, str) else raw) != head:
                raise ValueError("stale task revision, request a new review")

    def _audit(self, conn, tenant, actor, state, key, digest):
        value = "?::jsonb" if self.placeholder == "%s" else "?"
        self._sql(conn, f"""INSERT INTO audit_log(tenant_id,actor,action,resource,detail_json,created_at)
            VALUES (?,?,?,?,{value},?)""", (tenant, actor, "repair."+state, key, json.dumps({"digest": digest}),
                                             datetime.now(timezone.utc).isoformat()))

    def save(self, tenant, actor, task_id, head, finding_id, policy, patch):
        digest = _digest(task_id, head, finding_id, policy, patch)
        key = digest[:32]
        with self.connect() as conn:
            self._guard(conn, tenant, task_id, head)
            created = self._sql(conn, """INSERT INTO review_repairs
                (id,tenant_id,task_id,finding_id,head_sha,digest,policy,patch,state,author)
                VALUES (?,?,?,?,?,?,?,?,'preview',?) ON CONFLICT(id) DO NOTHING""",
                (key, tenant, task_id, finding_id, head, digest, policy, patch, actor))
            if created.rowcount:
                self._audit(conn, tenant, actor, "preview", key, digest)
            return self._read(conn, tenant, key)

    def finish(self, tenant, actor, preview, reason, checks):
        key = preview["id"]
        with self.connect() as conn:
            self._guard(conn, tenant, preview["task_id"], preview["head_sha"])
            current = self._read(conn, tenant, key)
            if preview["digest"] != current["digest"]:
                raise ValueError("repair digest mismatch")
            if current["state"] == "preview":
                state = "verified" if checks["passed"] else "failed"
                self._sql(conn, """UPDATE review_repairs SET state=?,reviewer=?,reason=?,checks=?
                    WHERE id=? AND state='preview'""", (state, actor, reason, json.dumps(checks), key))
                self._audit(conn, tenant, actor, state, key, preview["digest"])
            return self._read(conn, tenant, key)


def _source(service, tenant, task_id, finding_id):
    task = service.store.get(task_id, tenant)
    if not task or not service.store.repository_allowed(tenant, task["repository"], True):
        raise PermissionError("repair requires an explicit repository grant")
    policy = service.policies.resolve(tenant, task["repository"])
    if not policy.rules.get("allow_repair") or not policy.checkout:
        raise PermissionError("repair requires an enabled checkout policy")
    options = task["input"]
    if (not task.get("pull_request") or task["state"] != "SUCCESS" or options.get("expired")
            or options.get("shadow_of") or policy.version != options.get("policy_version")):
        raise ValueError("repair requires a current completed primary review")
    report = task["report"]
    finding = next((f for f in report["findings"] if finding_id and
                    f["gate"].get("finding_id") == finding_id), None)
    if not finding or finding["source"] != "behavior" or not finding["gate"].get("passed"):
        raise ValueError("repair requires confirmed behavioral evidence")
    path = finding["path"]
    if not path.endswith(".py") or policy.decision(path)["scope"] != "review":
        raise ValueError("repair supports in-scope Python functions only")
    execution = report["execution"]
    snap = execution["snapshot"]
    head = snap["head_sha"]
    if not head or head != revision(options) or snap["mode"] != "git" or snap["gaps"]:
        raise ValueError("repair requires a complete pinned Git snapshot")
    diff = service.store.get_task_payload(task_id)
    if not diff or sha256(diff.encode()).hexdigest() != execution["revision"]["diff_sha256"]:
        raise ValueError("review source is no longer available")
    source = capture(policy, diff, snap["anchor_sha"], head)
    if source.gaps or path not in source.base or path not in source.head:
        raise ValueError("repair source does not match the reviewed revision")
    ids = {ref["evidence_id"] for ref in finding["evidence_refs"] if ref.get("tool") == "behavior"}
    decisions = execution["behavior"]["decisions"]
    proofs = [d["witness"] for d in decisions if d["status"] == "confirmed" and d["candidate"] in ids]
    if not proofs or any(p["change"]["path"] != path or p["after"]["sha"] != head for p in proofs):
        raise ValueError("repair evidence mismatch")
    symbol = proofs[0]["symbol"]
    witnesses = []
    for decision in decisions:
        proof = decision["witness"]
        if proof["symbol"] != symbol or proof["change"]["path"] != path:
            continue
        if decision["status"] == "confirmed":
            witnesses.append(proof)
        elif decision["reason"] == "assertion-still-holds":
            witnesses.append(dict(proof, preserve=True))
    _check_remote(service, task)
    return task, policy, path, source.base[path], source.head[path], witnesses


def _check_remote(service, task):
    options = task["input"]
    if options.get("github_revision"):
        github = service.github_client_for_installation(options.get("installation_id"))
        pull = github.get_pull_request(task["repository"], task["pull_request"])
        if pull_revision(pull) != tuple(options["github_revision"]) or pull.get("state") != "open":
            raise ValueError("stale or closed pull request")


def _span(content, symbol):
    definitions = [n for n in ast.parse(content).body if isinstance(n, ast.FunctionDef) and n.name == symbol]
    if len(definitions) != 1:
        raise ValueError("repair requires one top-level function")
    node, = definitions
    return slice(node.lineno-1, node.end_lineno)


def _proposal(path, base, head, symbol):
    lines = head.splitlines(keepends=True)
    revised = lines.copy()
    revised[_span(head, symbol)] = base.splitlines(keepends=True)[_span(base, symbol)]
    return "".join(difflib.unified_diff(lines, revised, "a/"+path, "b/"+path))


def _apply(path, head, proposal):
    if not isinstance(proposal, str) or len(proposal.encode()) > 32768:
        raise ValueError("expected one patch up to 32 KiB")
    change, = parse_unified_patch(proposal, [path])
    result = apply_file_patch(head, change)
    if result == head:
        raise ValueError("repair patch must change the source")
    return result


def preview_fix(service, tenant, actor, task_id, finding_id, patch):
    task, policy, path, base, head, proofs = _source(service, tenant, task_id, finding_id)
    if patch is None:
        patch = _proposal(path, base, head, proofs[0]["symbol"])
    _apply(path, head, patch)
    return service.store.repairs.save(tenant, actor, task_id, revision(task["input"]), finding_id,
                                      policy.version, patch)


def verify(base, original, patched, proofs, timeout):
    """No imports, commands or fixtures from the reviewed repository enter the child environment."""
    data = json.dumps([base, original, patched, proofs]).encode()
    script = Path(__file__).resolve().parent / "review" / "repair_check.py"
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    with tempfile.TemporaryDirectory(prefix="review-check-") as root:
        try:
            run = subprocess.run([sys.executable, "-I", "-B", "-S", str(script)], input=data, env=env,
                                 cwd=root, timeout=min(timeout, 30), capture_output=True, check=True)
            return json.loads(run.stdout)
        except (subprocess.SubprocessError, OSError, ValueError):
            return {"passed": False, "mode": "isolated-static", "reason": "checker-unavailable"}


def approve_fix(service, tenant, actor, key, digest, head_sha, reason):
    preview = service.store.repairs.get(tenant, key)
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise ValueError("repair approval requires a reason")
    task_id, finding_id, patch = preview["task_id"], preview["finding_id"], preview["patch"]
    if digest != preview["digest"] or head_sha != preview["head_sha"]:
        raise ValueError("approval must match the exact patch digest and revision")
    task, policy, path, base, head, proofs = _source(service, tenant, task_id, finding_id)
    if digest != _digest(task_id, head_sha, finding_id, policy.version, patch):
        raise ValueError("repair has changed since preview")
    if preview["state"] != "preview":
        return preview
    patched = _apply(path, head, patch)
    checks = verify(base, head, patched, proofs, service.settings.repair_verify_timeout_seconds)
    _check_remote(service, task)
    return service.store.repairs.finish(tenant, actor, preview, reason, checks)
