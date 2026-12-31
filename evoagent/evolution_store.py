"""Tenant-owned evaluation data and prompt versions for SQLite and PostgreSQL."""

import json
from datetime import UTC, datetime

from .records import Records


def _now():
    return datetime.now(UTC).isoformat()


def _case(row):
    item = dict(row)
    item["expected"] = json.loads(item.pop("expected_json"))
    item["active"] = bool(item["active"])
    return item


class EvolutionStore(Records):
    def save_evaluation_case(self, name, split, diff, expected, source="manual", active=True,
                             tenant_id="default", *, shared=False):
        # Only the service's own fixtures have the reserved empty owner. Never infer it from source.
        owner = "" if shared else tenant_id or "default"
        with self.connect() as conn:
            self._sql(conn, """INSERT INTO evaluation_cases
                (tenant_id,name,split,diff,expected_json,source,active,created_at) VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(tenant_id,name) DO NOTHING""",
                (owner, name, split, diff, json.dumps(expected, ensure_ascii=False), source, active, _now()))
            row = self._sql(conn, "SELECT * FROM evaluation_cases WHERE tenant_id=? AND name=?",
                            (owner, name)).fetchone()
        item = _case(row)
        if (item["split"], item["diff"], item["expected"]) != (split, diff, expected):
            raise ValueError("evaluation case names are immutable; use a new name for revised content")
        return item

    def list_evaluation_cases(self, split=None, active_only=True, limit=100, tenant_id="default"):
        query = "SELECT * FROM evaluation_cases WHERE tenant_id IN (?, '')"
        params = [tenant_id or "default"]
        if split:
            query += " AND split=?"
            params.append(split)
        if active_only:
            query += " AND active=TRUE"
        # New tenant examples first. Use the shipped fixtures in stable order to fill spare slots.
        query += " ORDER BY CASE WHEN tenant_id='' THEN id ELSE -id END LIMIT ?"
        params.append(max(1, min(limit, 500)))
        with self.connect() as conn:
            return [_case(row) for row in self._sql(conn, query, params)]

    def save_evolution_run(self, run):
        with self.connect() as conn:
            self._sql(conn, """INSERT INTO evolution_runs
                (id,tenant_id,skill_name,candidate_version,baseline_version,decision,
                 candidate_score,baseline_score,metrics_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (run["id"], run.get("tenant_id", "default"), run["skill_name"], run["candidate_version"],
                 run.get("baseline_version"), run["decision"], run["candidate_score"],
                 run["baseline_score"], json.dumps(run["metrics"], ensure_ascii=False), run["created_at"]))
        return run

    def list_evolution_runs(self, limit=50, tenant_id="default"):
        with self.connect() as conn:
            rows = self._sql(conn, """SELECT * FROM evolution_runs WHERE tenant_id=?
                ORDER BY created_at DESC LIMIT ?""", (tenant_id, max(1, min(limit, 200))))
            runs = [dict(row) for row in rows]
        for run in runs:
            run["metrics"] = json.loads(run.pop("metrics_json"))
        return runs

    def update_evolution_run(self, run_id, decision, metrics, tenant_id="default"):
        with self.connect() as conn:
            return self._sql(conn, """UPDATE evolution_runs SET decision=?,metrics_json=?
                WHERE id=? AND tenant_id=?""",
                (decision, json.dumps(metrics, ensure_ascii=False), run_id, tenant_id)).rowcount == 1

    def save_skill_version(self, skill_name, prompt, score, activate=False, tenant_id="default"):
        with self.connect() as conn:
            self.lock_scope(conn, f"prompt:{tenant_id}:{skill_name}")
            row = self._sql(conn, """SELECT COALESCE(MAX(version),0) AS version,
                MAX(CASE WHEN active THEN version END) AS parent FROM skill_versions
                WHERE tenant_id=? AND skill_name=?""", (tenant_id, skill_name)).fetchone()
            version = row["version"] + 1
            if activate:
                self._sql(conn, "UPDATE skill_versions SET active=FALSE WHERE tenant_id=? AND skill_name=? AND active",
                          (tenant_id, skill_name))
            self._sql(conn, """INSERT INTO skill_versions
                (tenant_id,skill_name,version,prompt,score,active,parent_version,created_at)
                VALUES (?,?,?,?,?,?,?,?)""", (tenant_id, skill_name, version, prompt, score, activate,
                                             row["parent"], _now()))
        return {"skill_name": skill_name, "version": version, "score": score, "active": activate}

    def get_active_skill_version(self, skill_name, tenant_id="default"):
        with self.connect() as conn:
            row = self._sql(conn, """SELECT * FROM skill_versions
                WHERE tenant_id=? AND skill_name=? AND active ORDER BY version DESC LIMIT 1""",
                (tenant_id, skill_name)).fetchone()
        return dict(row) if row else None

    def active_review_prompt(self, tenant_id):
        with self.connect() as conn:
            row = self._sql(conn, """SELECT v.prompt,r.metrics_json FROM skill_versions v
                LEFT JOIN evolution_runs r ON r.tenant_id=v.tenant_id AND r.skill_name=v.skill_name
                AND r.candidate_version=v.version
                WHERE v.tenant_id=? AND v.skill_name='llm-review' AND v.active
                ORDER BY v.version DESC, r.created_at DESC LIMIT 1""", (tenant_id,)).fetchone()
        if not row:
            return "", {}
        metrics = json.loads(row["metrics_json"] or "{}")
        return row["prompt"], (metrics.get("structured_candidate") or {}).get("candidate") or {}

    def list_skill_versions(self, skill_name, tenant_id="default"):
        with self.connect() as conn:
            return [dict(row) for row in self._sql(conn, """SELECT * FROM skill_versions
                WHERE tenant_id=? AND skill_name=? ORDER BY version DESC""", (tenant_id, skill_name))]

    def activate_skill_version(self, skill_name, version, tenant_id="default"):
        with self.connect() as conn:
            self.lock_scope(conn, f"prompt:{tenant_id}:{skill_name}")
            if not self._sql(conn, """SELECT 1 FROM skill_versions
                    WHERE tenant_id=? AND skill_name=? AND version=?""",
                    (tenant_id, skill_name, version)).fetchone():
                return False
            self._sql(conn, """UPDATE skill_versions SET active=(version=?)
                WHERE tenant_id=? AND skill_name=?""", (version, tenant_id, skill_name))
        return True
