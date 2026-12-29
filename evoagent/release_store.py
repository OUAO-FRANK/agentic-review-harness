"""One rollout transaction contract for SQLite and PostgreSQL."""
from datetime import datetime, timezone
import json
import uuid

from .records import Records


def _now():
    return datetime.now(timezone.utc).isoformat()


class ReleaseStore(Records):
    def initialize(self, conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS review_versions (
            tenant_id TEXT NOT NULL, skill_name TEXT NOT NULL, version INTEGER NOT NULL,
            manifest TEXT NOT NULL, PRIMARY KEY(tenant_id,skill_name,version)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS review_generation (
            tenant_id TEXT NOT NULL, skill_name TEXT NOT NULL, generation TEXT NOT NULL,
            original_version INTEGER, cost_limit DOUBLE PRECISION, PRIMARY KEY(tenant_id,skill_name)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS release_samples (
            generation TEXT NOT NULL, task_id TEXT NOT NULL, PRIMARY KEY(generation,task_id)
        )""")
        if self.placeholder == "%s":
            for column, spec in (("max_disagreement_rate", "DOUBLE PRECISION DEFAULT 0.2"),
                                 ("auto_promote", "INTEGER DEFAULT 0"), ("shadow_samples", "INTEGER DEFAULT 0"),
                                 ("disagreements", "INTEGER DEFAULT 0")):
                conn.execute(f"ALTER TABLE deployments ADD COLUMN IF NOT EXISTS {column} {spec} NOT NULL")
            conn.execute("""CREATE TABLE IF NOT EXISTS release_observations (
                id BIGSERIAL PRIMARY KEY, tenant_id TEXT NOT NULL, skill_name TEXT NOT NULL,
                task_id TEXT NOT NULL, lane TEXT NOT NULL, primary_json TEXT NOT NULL, candidate_json TEXT,
                disagreement DOUBLE PRECISION NOT NULL, candidate_failed INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )""")

    def configure(self, tenant, skill, config, *, actor=None, local_only=False):
        with self.connect() as conn:
            self.lock_scope(conn, f"rollout:{tenant}:{skill}")
            for lane in ("stable", "candidate"):
                version = config.get(lane + "_version")
                if version is None:
                    continue
                manifest = json.dumps(config.get(lane, {}), sort_keys=True)
                self._sql(conn, """INSERT INTO review_versions VALUES (?,?,?,?)
                    ON CONFLICT(tenant_id,skill_name,version) DO NOTHING""", (tenant, skill, version, manifest))
                previous = self._sql(conn, """SELECT manifest FROM review_versions
                    WHERE tenant_id=? AND skill_name=? AND version=?""", (tenant, skill, version)).fetchone()
                if lane in config and previous["manifest"] != manifest:
                    raise ValueError("a registered review version is immutable")
                bound = json.loads(previous["manifest"])
                if local_only and (bound.get("profile", "local") != "local" or "model" in bound):
                    raise ValueError("a local-only service cannot activate a model")
            self._sql(conn, """INSERT INTO deployments
                (tenant_id,skill_name,stable_version,candidate_version,canary_percent,shadow_percent,
                 max_error_rate,min_samples,status,samples,errors,updated_at,max_disagreement_rate,auto_promote)
                VALUES (?,?,?,?,?,?,?,?,'running',0,0,?,?,?)
                ON CONFLICT(tenant_id,skill_name) DO UPDATE SET stable_version=excluded.stable_version,
                candidate_version=excluded.candidate_version, canary_percent=excluded.canary_percent,
                shadow_percent=excluded.shadow_percent, max_error_rate=excluded.max_error_rate,
                min_samples=excluded.min_samples, status='running', samples=0,errors=0,shadow_samples=0,
                disagreements=0,updated_at=excluded.updated_at,max_disagreement_rate=excluded.max_disagreement_rate,
                auto_promote=excluded.auto_promote""",
                (tenant, skill, config.get("stable_version"), config["candidate_version"],
                 config.get("canary_percent", 0), config.get("shadow_percent", 0), config.get("max_error_rate", .1),
                 config.get("min_samples", 20), _now(), config.get("max_disagreement_rate", .2),
                 int(config.get("auto_promote", False))))
            self._sql(conn, """INSERT INTO review_generation VALUES (?,?,?,?,?)
                ON CONFLICT(tenant_id,skill_name) DO UPDATE SET generation=excluded.generation,
                original_version=excluded.original_version,cost_limit=excluded.cost_limit""",
                (tenant, skill, uuid.uuid4().hex, config.get("stable_version"), config.get("max_candidate_cost_usd")))
            active = self._read(conn, tenant, skill)
            if actor:
                self.write_audit(conn, tenant, actor, "deployment.configure", skill,
                                 {**config, "generation": active["generation"]})
            return active

    def _read(self, conn, tenant, skill):
        row = self._sql(conn, """SELECT d.*,g.generation,g.original_version,g.cost_limit,
                a.manifest AS stable,b.manifest AS candidate FROM deployments d
                LEFT JOIN review_generation g ON g.tenant_id=d.tenant_id AND g.skill_name=d.skill_name
                LEFT JOIN review_versions a ON a.tenant_id=d.tenant_id AND a.skill_name=d.skill_name
                    AND a.version=d.stable_version
                LEFT JOIN review_versions b ON b.tenant_id=d.tenant_id AND b.skill_name=d.skill_name
                    AND b.version=d.candidate_version
                WHERE d.tenant_id=? AND d.skill_name=?""", (tenant, skill)).fetchone()
        if not row:
            return
        data = dict(row)
        for lane in ("stable", "candidate"):
            data[lane] = json.loads(data[lane] or "{}")
        if isinstance(data["updated_at"], datetime):
            data["updated_at"] = data["updated_at"].isoformat()
        return data

    def get(self, tenant, skill):
        with self.connect() as conn:
            return self._read(conn, tenant, skill)

    def _finish(self, conn, tenant, skill, state, version):
        self._sql(conn, """UPDATE deployments SET status=?,stable_version=?,canary_percent=0,
            shadow_percent=0,updated_at=? WHERE tenant_id=? AND skill_name=?""",
            (state, version, _now(), tenant, skill))

    def rollback(self, tenant, skill, generation, *, actor=None):
        with self.connect() as conn:
            self.lock_scope(conn, f"rollout:{tenant}:{skill}")
            rollout = self._read(conn, tenant, skill)
            if not rollout or not generation or generation != rollout["generation"]:
                raise ValueError("deployment generation changed")
            self._finish(conn, tenant, skill, "rolled_back", rollout["original_version"])
            if actor:
                self.write_audit(conn, tenant, actor, "deployment.rollback", skill, {"generation": generation})
            return self._read(conn, tenant, skill)

    def observe(self, tenant, skill, failed, *, generation=None, task_id=None, comparison=None):
        with self.connect() as conn:
            self.lock_scope(conn, f"rollout:{tenant}:{skill}")
            rollout = self._read(conn, tenant, skill)
            if (not rollout or rollout["status"] != "running"
                    or (generation and generation != rollout["generation"])):
                return rollout
            if task_id and rollout["generation"]:
                new = self._sql(conn, """INSERT INTO release_samples VALUES (?,?)
                    ON CONFLICT(generation,task_id) DO NOTHING""", (rollout["generation"], task_id))
                if not new.rowcount:
                    return rollout
            difference = 0
            comparable = False
            if comparison:
                primary, candidate, lane, difference = comparison
                self._sql(conn, """INSERT INTO release_observations
                    (tenant_id,skill_name,task_id,lane,primary_json,candidate_json,disagreement,
                     candidate_failed,created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (tenant, skill, task_id, lane, json.dumps(primary), json.dumps(candidate),
                     difference, int(failed), _now()))
                # A partial or expired baseline can neither validate nor refute a candidate.
                # A candidate failure still counts against its own error budget.
                comparable = not primary.get("regressions")
                if not comparable and not failed:
                    return rollout
            self._sql(conn, """UPDATE deployments SET samples=samples+1,errors=errors+?,
                shadow_samples=shadow_samples+?,disagreements=disagreements+?,updated_at=?
                WHERE tenant_id=? AND skill_name=?""",
                (int(failed), int(comparable), int(comparable and difference > 0), _now(), tenant, skill))
            current = self._read(conn, tenant, skill)
            if current["samples"] < current["min_samples"]:
                return current
            failed_rate = current["errors"] / current["samples"]
            shadow_ready = current["shadow_samples"] >= current["min_samples"]
            mismatch_rate = current["disagreements"] / max(1, current["shadow_samples"])
            if (failed_rate > current["max_error_rate"]
                    or (shadow_ready and mismatch_rate > current["max_disagreement_rate"])):
                self._finish(conn, tenant, skill, "rolled_back", current["original_version"])
            elif shadow_ready and current["auto_promote"] and not failed:
                self._finish(conn, tenant, skill, "promoted", current["candidate_version"])
            return self._read(conn, tenant, skill)

    def observations(self, tenant, skill, limit=100):
        with self.connect() as conn:
            rows = self._sql(conn, """SELECT * FROM release_observations WHERE tenant_id=?
                AND skill_name=? ORDER BY id DESC LIMIT ?""", (tenant, skill, min(500, max(1,limit)))).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            item["primary"] = json.loads(item.pop("primary_json"))
            item["candidate"] = json.loads(item.pop("candidate_json") or "null")
            output.append(item)
        return output
