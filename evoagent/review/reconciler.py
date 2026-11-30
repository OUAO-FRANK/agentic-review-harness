"""Track finding identities and lifecycle states across review heads."""

import hashlib

from ..finding_identity import canonical_identity


class FindingReconciler:
    def __init__(self, store=None):
        self.store = store
        self._states = {}
        self._previous = {}

    @staticmethod
    def identity(finding):
        rule = canonical_identity(finding.rule_id, getattr(finding, "cwe", None))
        value = "%s\0%s\0%d" % (finding.path, rule, finding.line)
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]

    def reconcile(self, repository, pull_request, head_sha, findings):
        scope = (repository, pull_request)
        previous = self._previous.get(scope, set())
        persisted = (
            self.store.load_finding_states(repository, pull_request)
            if self.store else {}
        )
        current = {}
        for finding in findings:
            finding_id = self.identity(finding)
            current[finding_id] = finding

        output = []
        for finding_id, finding in current.items():
            prior = self._states.get((scope, finding_id), persisted.get(finding_id, {}))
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
            self._states[(scope, finding_id)] = state
            if self.store:
                self.store.save_finding_state(repository, pull_request, state)
            output.append(state.copy())

        prior_ids = previous or {
            finding_id for finding_id, state in persisted.items()
            if state.get("status") in {"ACTIVE", "REOPENED"}
        }
        for finding_id in prior_ids - set(current):
            prior = self._states.get(
                (scope, finding_id), persisted.get(finding_id, {})
            )
            resolved = dict(prior, head_sha=head_sha, status="RESOLVED")
            self._states[(scope, finding_id)] = resolved
            if self.store:
                self.store.save_finding_state(repository, pull_request, resolved)
            output.append(resolved.copy())

        self._previous[scope] = set(current)
        return output
