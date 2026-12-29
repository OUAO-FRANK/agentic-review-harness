"""Shared SQLite and PostgreSQL operations for operator-managed tenant access."""
from datetime import datetime, timezone
import json
import re
from uuid import uuid4

from .auth import ROLE_PERMISSIONS
from .records import Records


def valid_repository(name):
    return (isinstance(name, str) and len(name) <= 250 and bool(re.fullmatch(r"[\w.-]+/[\w.-]+", name, re.ASCII))
            and not any(part in {".", ".."} for part in name.split("/")))


def valid_installation(value):
    return type(value) is int and 0 < value < 2**63


class TenantAccess(Records):
    def save_installation(self, installation_id, account_login, tenant_id="default", *, actor="operator"):
        if not valid_installation(installation_id) or not re.fullmatch(r"[\w.-]{1,100}", account_login, re.ASCII):
            raise ValueError("invalid installation id or account")
        with self.connect() as conn:
            created = self._sql(conn, """INSERT INTO installations
                (installation_id,account_login,created_at,tenant_id) VALUES (?,?,?,?)
                ON CONFLICT(installation_id) DO NOTHING""",
                (installation_id, account_login, datetime.now(timezone.utc).isoformat(), tenant_id))
            if created.rowcount:
                self.write_audit(conn, tenant_id, actor, "installation.bind", str(installation_id),
                                 {"account": account_login})
                return
            existing = self._sql(conn, """SELECT tenant_id,account_login FROM installations
                WHERE installation_id=?""", (installation_id,)).fetchone()
            if existing["tenant_id"] != tenant_id or existing["account_login"].lower() != account_login.lower():
                raise ValueError("installation already bound to another tenant or account")

    def installation_tenant(self, installation_id):
        with self.connect() as conn:
            row = self._sql(conn, "SELECT tenant_id FROM installations WHERE installation_id=?",
                            (installation_id,)).fetchone()
        return row["tenant_id"] if row else None

    def create_user(self, user_id, username, password_hash, tenant_id, role):
        """Startup bootstrap is insert-only. Never reinstate a changed role on restart."""
        with self.connect() as conn:
            if self._insert_user(conn, user_id, username, password_hash):
                self._set_role(conn, user_id, username, tenant_id, role, "bootstrap")

    def _insert_user(self, conn, user_id, username, password_hash):
        return self._sql(conn, """INSERT INTO users(id,username,password_hash,created_at)
            VALUES (?,?,?,?) ON CONFLICT(username) DO NOTHING""",
            (user_id, username, password_hash, datetime.now(timezone.utc).isoformat())).rowcount

    def _set_role(self, conn, user_id, username, tenant, role, actor):
        if role not in ROLE_PERMISSIONS:
            raise ValueError("unknown role")
        self._sql(conn, """INSERT INTO memberships(user_id,tenant_id,role) VALUES (?,?,?)
            ON CONFLICT(user_id,tenant_id) DO UPDATE SET role=excluded.role""", (user_id, tenant, role))
        self.write_audit(conn, tenant, actor, "member.role", username, {"role": role})

    def enroll_member(self, tenant_id, username, role, *, actor, password_hash=None):
        """An existing identity must be selected explicitly, never by a failed insert."""
        with self.connect() as conn:
            if password_hash is not None:
                user_id = str(uuid4())
                if not self._insert_user(conn, user_id, username, password_hash):
                    raise ValueError("username already exists, specify --existing to grant access")
            else:
                user = self._sql(conn, "SELECT id,active FROM users WHERE username=?", (username,)).fetchone()
                if not user or not user["active"]:
                    raise ValueError("unknown or inactive user")
                user_id = user["id"]
            self._set_role(conn, user_id, username, tenant_id, role, actor)

    def get_user(self, username):
        with self.connect() as conn:
            row = self._sql(conn, "SELECT id,username,password_hash,active FROM users WHERE username=?",
                            (username,)).fetchone()
            if not row:
                return None
            roles = self._sql(conn, "SELECT tenant_id,role FROM memberships WHERE user_id=?",
                              (row["id"],)).fetchall()
        return {**dict(row), "memberships": [dict(item) for item in roles]}

    def active_role(self, user_id, tenant_id):
        with self.connect() as conn:
            user = self._sql(conn, """SELECT u.active,m.role FROM users u JOIN memberships m ON u.id=m.user_id
                WHERE m.user_id=? AND m.tenant_id=?""", (user_id, tenant_id)).fetchone()
            return user["role"] if user and user["active"] else None

    def grant_repository(self, tenant_id, repository, auto_fix=False, *, actor="operator"):
        if not valid_repository(repository):
            raise ValueError("expected repository owner/name")
        name = repository.lower()
        with self.connect() as conn:
            # Apply the new permission to any pre-existing mixed-case rows, too.
            self.lock_scope(conn, f"grant:{tenant_id}:{name}")
            changed = self._sql(conn, """UPDATE repository_grants SET auto_fix=?
                WHERE tenant_id=? AND LOWER(repository)=?""", (auto_fix, tenant_id, name))
            if not changed.rowcount:
                self._sql(conn, "INSERT INTO repository_grants(tenant_id,repository,auto_fix) VALUES (?,?,?)",
                          (tenant_id, name, auto_fix))
            self.write_audit(conn, tenant_id, actor, "repository.grant", name, {"allow_repair": auto_fix})

    def repository_allowed(self, tenant_id, repository, require_auto_fix=False):
        # A single statement keeps the empty allowlist and matching rows on the same snapshot.
        with self.connect() as conn:
            result = self._sql(conn, """SELECT COUNT(*) AS total,
                MAX(CASE WHEN LOWER(repository)=? THEN 1 ELSE 0 END) AS listed,
                MIN(CASE WHEN LOWER(repository)=? AND NOT auto_fix THEN 0 ELSE 1 END) AS repair
                FROM repository_grants WHERE tenant_id=?""", (repository.lower(), repository.lower(), tenant_id)
            ).fetchone()
        if not result["total"]:
            return not require_auto_fix
        return bool(result["listed"] and (not require_auto_fix or result["repair"]))

    def audit(self, tenant_id, actor, action, resource, detail=None):
        with self.connect() as conn:
            self.write_audit(conn, tenant_id, actor, action, resource, detail or {})

    def list_audit(self, tenant_id, limit=100):
        with self.connect() as conn:
            rows = self._sql(conn, """SELECT actor,action,resource,detail_json,created_at FROM audit_log
                WHERE tenant_id=? ORDER BY id DESC LIMIT ?""", (tenant_id, max(1, min(limit, 500)))).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            raw = item.pop("detail_json")
            item["detail"] = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(item["created_at"], datetime):
                item["created_at"] = item["created_at"].isoformat()
            items.append(item)
        return items
