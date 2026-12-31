"""Durable human decisions. Closing a case never changes the original machine report."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import time
import uuid

from .records import Records
from .review.reconciler import FindingReconciler


def _id(*values):
    text = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return sha256(text.encode()).hexdigest()[:32]


def _input(row):
    value = row["input_json"]
    return json.loads(value) if isinstance(value, str) else value


def revision(options):
    if options.get("github_revision"):
        return options["github_revision"][1]
    return options.get("head_sha") or options.get("diff_sha256", "")


def cohort(tenant, repository, number, digest):
    # Stable across PR updates, actors and model versions. No split selected by the submitter.
    bucket = int(_id(tenant, repository.lower(), number or digest), 16) % 10
    return "holdout" if bucket == 0 else "control" if bucket == 1 else "development"


class ReviewInbox(Records):
    @staticmethod
    def initialize(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS review_cases (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),
            repository TEXT NOT NULL, pull_request INTEGER, head_sha TEXT NOT NULL,
            state TEXT NOT NULL, owner TEXT, reason TEXT NOT NULL, detail TEXT NOT NULL,
            created DOUBLE PRECISION NOT NULL, updated DOUBLE PRECISION NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS cases_tenant ON review_cases(tenant_id,state,updated)")
        conn.execute("CREATE INDEX IF NOT EXISTS cases_task ON review_cases(task_id)")
        conn.execute("""CREATE TABLE IF NOT EXISTS case_history (
            id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES review_cases(id),
            actor TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, created DOUBLE PRECISION NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS history_case ON case_history(case_id,created)")
        conn.execute("""CREATE TABLE IF NOT EXISTS review_labels (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),
            head_sha TEXT NOT NULL, finding_id TEXT NOT NULL, category TEXT NOT NULL, state TEXT NOT NULL,
            actor TEXT NOT NULL, split TEXT NOT NULL, input_digest TEXT NOT NULL,
            failure_id BIGINT NOT NULL, reviewer TEXT, decision TEXT, decided DOUBLE PRECISION,
            created DOUBLE PRECISION NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS label_queue ON review_labels(tenant_id,state,created)")
        conn.execute("CREATE INDEX IF NOT EXISTS label_run ON review_labels(task_id)")

    def collect(self, conn, task_id, report):
        for finding in report.findings:
            finding.gate["finding_id"] = FindingReconciler.identity(finding)
        execution = report.execution
        candidates = [c for c in execution.get("candidates", []) if c["status"] == "needs-review"]
        for decision in execution.get("behavior", {}).get("decisions", []):
            if decision["status"] != "needs-review":
                continue
            witness = decision["witness"]
            candidates.append({"raw": {**witness["change"], "title": witness["symbol"]},
                               "witness": witness, "reason": decision["reason"],
                               "missing": [decision["reason"]]})
        if not candidates:
            return
        row = self._sql(conn, "SELECT tenant_id,input_json FROM tasks WHERE id=?", (task_id,)).fetchone()
        head = revision(_input(row)) or revision(execution.get("revision", {}))
        keys = []
        for candidate in candidates:
            key = _id(task_id, candidate.get("raw"), candidate.get("reason"))
            if key in keys:
                continue
            now = time.time()
            self._sql(conn, """INSERT INTO review_cases
                (id,tenant_id,task_id,repository,pull_request,head_sha,state,reason,detail,created,updated)
                VALUES (?,?,?,?,?,?,'open',?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                (key, row["tenant_id"], task_id, report.repository, report.pull_request, head,
                 candidate["reason"], json.dumps(candidate), now, now))
            keys.append(key)
        execution["case_ids"] = keys

    def _active_filter(self):
        # Use the same revision rule for totals, pagination and decisions.
        head = ("COALESCE(t.input_json->'github_revision'->>1,t.input_json->>'head_sha',t.input_json->>'diff_sha256')"
                if self.placeholder == "%s" else
                "COALESCE(json_extract(t.input_json,'$.github_revision[1]'),json_extract(t.input_json,'$.head_sha'),"
                "json_extract(t.input_json,'$.diff_sha256'))")
        return f"""c.state IN ('open','claimed','deferred') AND (c.pull_request IS NULL OR
            (SELECT t.id=c.task_id OR {head}=c.head_sha FROM tasks t
             WHERE t.tenant_id=c.tenant_id AND LOWER(t.repository)=LOWER(c.repository)
               AND t.pull_request=c.pull_request AND {self._latest_primary_revision()}))"""

    def counts(self, tenant):
        with self.connect() as conn:
            return dict(self._sql(conn, f"""SELECT
                (SELECT COUNT(*) FROM review_cases c WHERE tenant_id=? AND {self._active_filter()}) AS active,
                (SELECT COUNT(*) FROM review_labels WHERE tenant_id=? AND state='pending') AS pending""",
                (tenant, tenant)).fetchone())

    def _cases(self, conn, rows):
        if not rows:
            return []
        cases = {}
        for row in rows:
            case = dict(row)
            case["candidate"] = json.loads(case.pop("detail"))
            case["missing"] = case["candidate"].get("missing") or [case["reason"]]
            case["history"] = []
            cases[case["id"]] = case
        marks = ",".join("?" for _ in cases)
        history = self._sql(conn, f"""SELECT case_id,action,actor,reason,created FROM case_history
            WHERE case_id IN ({marks}) ORDER BY created,id""", tuple(cases))
        for item in history:
            event = dict(item)
            cases[event.pop("case_id")]["history"].append(event)
        return list(cases.values())

    def list_cases(self, tenant, task_id=None, *, active=False, limit=100):
        sql = "SELECT * FROM review_cases c WHERE tenant_id=?"
        args = [tenant]
        if task_id:
            sql += " AND task_id=?"
            args.append(task_id)
        if active:
            sql += " AND " + self._active_filter()
        with self.connect() as conn:
            rows = self._sql(conn, sql+" ORDER BY updated DESC LIMIT ?", (*args, min(max(limit,1),500))).fetchall()
            return self._cases(conn, rows)

    def _get(self, conn, tenant, case_id):
        row = self._sql(conn, "SELECT * FROM review_cases WHERE id=? AND tenant_id=?",
                        (case_id, tenant)).fetchone()
        if not row:
            raise PermissionError("review case unavailable")
        return row

    def _current(self, conn, row):
        if not row["pull_request"]:
            return True
        latest = self.latest_revision_input(conn, row["tenant_id"], row["repository"], row["pull_request"])
        return latest["id"] == row["task_id"] or revision(_input(latest)) == row["head_sha"]

    def act(self, tenant, case_id, actor, action, reason, head, *, key=None):
        if action not in ("claim", "accept", "reject", "defer"):
            raise ValueError("unsupported case action")
        if not isinstance(reason, str) or (action != "claim" and not reason.strip()) or len(reason) > 2000:
            raise ValueError("a short decision reason is required")
        event_id = _id(case_id, actor, key or uuid.uuid4().hex)
        with self.connect() as conn:
            self.lock_scope(conn, "retention:" + tenant)
            case = self._get(conn, tenant, case_id)
            if not head or head != case["head_sha"]:
                raise ValueError("review revision differs")
            prior = self._sql(conn, "SELECT * FROM case_history WHERE id=?", (event_id,)).fetchone()
            if prior:
                if (prior["action"], prior["reason"]) != (action, reason):
                    raise ValueError("event key already used for another action")
                return self._cases(conn, [case])[0]
            if not self._current(conn, case):
                raise ValueError("stale review, request a review of the current revision")
            if case["state"] in ("accepted", "rejected", "expired"):
                raise ValueError("case already closed")
            if case["owner"] and case["owner"] != actor:
                raise PermissionError("another reviewer owns this case")
            state = {"claim": "claimed", "accept": "accepted", "reject": "rejected", "defer": "deferred"}[action]
            now = time.time()
            self._sql(conn, "UPDATE review_cases SET owner=?,state=?,updated=? WHERE id=?",
                      (actor, state, now, case_id))
            self._sql(conn, """INSERT INTO case_history (id,case_id,actor,action,reason,created)
                VALUES (?,?,?,?,?,?)""", (event_id, case_id, actor, action, reason, now))
            return self._cases(conn, [self._get(conn, tenant, case_id)])[0]

    def submit(self, task, category, finding, note, actor, *, event_key=None):
        report = task["report"]
        revision_info = report["execution"].get("revision", {})
        tenant = task["tenant_id"]
        head = revision(task["input"]) or revision(revision_info)
        digest = revision_info.get("diff_sha256", "")
        if not head or not isinstance(note, str) or len(note) > 2000:
            raise ValueError("feedback requires a version and a short note")
        if category == "missed_issue":
            if not note.strip():
                raise ValueError("describe the missed issue")
            finding_id = _id(task["id"], "missed", finding, note)
        else:
            finding = finding or {}
            if not isinstance(finding, dict):
                raise ValueError("feedback requires a recorded finding")
            requested = finding.get("finding_id") or (finding.get("gate") or {}).get("finding_id")
            matches = [item for item in report["findings"]
                       if (not requested or item["gate"].get("finding_id") == requested)
                       and all(finding.get(k, item[k]) == item[k] for k in ("path", "line", "rule_id"))]
            if len(matches) != 1 or not (requested or {"path","line","rule_id"} <= finding.keys()):
                raise ValueError("feedback must identify an original finding")
            finding = matches[0]
            finding_id = finding["gate"].get("finding_id") or _id(finding["path"], finding["line"], finding["rule_id"])
        partition = cohort(tenant, task["repository"], task["pull_request"], digest)
        label_id = _id(task["id"], actor, event_key or uuid.uuid4().hex)
        detail = {"finding": finding, "note": note, "label_id": label_id, "revision": revision_info,
                  "profile": report["execution"].get("profile"), "policy": task["input"].get("policy_version")}
        with self.connect() as conn:
            self.lock_scope(conn, "retention:" + tenant)
            if task["input"].get("shadow_of") or self._sql(
                conn, "SELECT 1 FROM review_expiry WHERE task_id=?", (task["id"],)
            ).fetchone():
                raise ValueError("review unavailable for feedback")
            prior = self._sql(conn, "SELECT * FROM review_labels WHERE id=?", (label_id,)).fetchone()
            if prior:
                if (prior["category"], prior["finding_id"]) != (category, finding_id):
                    raise ValueError("feedback key already used")
                return dict(prior)
            # Keep the original history readable. Only approved development records become eligible.
            value = "?::jsonb" if self.placeholder == "%s" else "?"
            case = self._sql(conn, f"""INSERT INTO failure_cases
                (task_id,category,payload_json,resolved,created_at)
                VALUES (?,?,{value},TRUE,?) RETURNING id""",
                (task["id"], category, json.dumps(detail), datetime.now(timezone.utc).isoformat())).fetchone()
            row = self._sql(conn, """INSERT INTO review_labels
                (id,tenant_id,task_id,head_sha,finding_id,category,state,actor,split,input_digest,failure_id,created)
                VALUES (?,?,?,?,?,?,'pending',?,?,?,?,?) RETURNING *""",
                (label_id, tenant, task["id"], head, finding_id, category, actor, partition, digest,
                 case["id"], time.time())).fetchone()
            return dict(row)

    def labels(self, tenant, task_id=None, *, pending=False):
        query = """SELECT l.*,f.payload_json FROM review_labels l JOIN failure_cases f ON f.id=l.failure_id
                   WHERE tenant_id=?"""
        params = [tenant]
        if task_id:
            query += " AND l.task_id=?"
            params.append(task_id)
        if pending:
            query += " AND l.state='pending'"
        with self.connect() as conn:
            rows = self._sql(conn, query+" ORDER BY created DESC LIMIT 200", params).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            data = item.pop("payload_json")
            item["detail"] = json.loads(data) if isinstance(data, str) else data
            output.append(item)
        return output

    def adjudicate(self, tenant, label_id, actor, approve, note):
        if type(approve) is not bool or not isinstance(note, str) or not note.strip() or len(note) > 2000:
            raise ValueError("a decision and a short reason are required")
        with self.connect() as conn:
            self.lock_scope(conn, "retention:" + tenant)
            row = self._sql(conn, "SELECT * FROM review_labels WHERE tenant_id=? AND id=?",
                            (tenant, label_id)).fetchone()
            if not row:
                raise PermissionError("feedback unavailable")
            if row["state"] != "pending":
                raise ValueError("label already reviewed")
            if approve and row["split"] == "development":
                self._sql(conn, "UPDATE failure_cases SET resolved=FALSE WHERE id=?", (row["failure_id"],))
            decided = self._sql(conn, """UPDATE review_labels SET state=?,reviewer=?,decision=?,decided=?
                WHERE id=? AND state='pending' RETURNING *""",
                ("approved" if approve else "rejected", actor, note, time.time(), label_id)).fetchone()
            return dict(decided)
