"""Track finding identities and lifecycle states across review heads."""

import hashlib

from ..finding_identity import canonical_identity


class FindingReconciler:
    def __init__(self, store=None):
        self.store = store
        self._states = {}

    @staticmethod
    def identity(finding):
        rule = canonical_identity(finding.rule_id, getattr(finding, "cwe", None))
        value = "%s\0%s\0%d" % (finding.path, rule, finding.line)
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]

    def reconcile(self, repository, pull_request, head_sha, findings, *, tenant_id="default"):
        if self.store:
            return self.store.finding_states.reconcile(
                tenant_id, repository, pull_request, head_sha, findings,
            )
        scope = (tenant_id, repository.lower(), pull_request)
        states = self._states.setdefault(scope, {})
        results = self.transitions(repository, pull_request, head_sha, findings, states)
        states.update((item["finding_id"], item.copy()) for item in results)
        return results

    @classmethod
    def transitions(cls, repository, pull_request, head_sha, findings, states, *, resolve_absent=True):
        current = {cls.identity(finding): finding for finding in findings}
        output = []
        for finding_id, finding in current.items():
            prior = states.get(finding_id, {})
            reopened = prior.get("status") == "RESOLVED"
            status = "REOPENED" if reopened else "ACTIVE"
            reopen_count = prior.get("reopen_count", 0) + int(reopened)
            state = {
                "finding_id": finding_id, "repository": repository,
                "pull_request": pull_request, "head_sha": head_sha,
                "status": status, "reopen_count": reopen_count,
                "path": finding.path, "line": finding.line,
                "rule_id": finding.rule_id, "title": finding.title,
            }
            output.append(state)

        if not resolve_absent:
            return output
        for finding_id in sorted(states.keys() - current.keys()):
            prior = states[finding_id]
            if prior["status"] in {"ACTIVE", "REOPENED"}:
                output.append(dict(prior, head_sha=head_sha, status="RESOLVED"))
        return output
