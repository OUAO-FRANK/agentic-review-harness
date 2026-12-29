"""One transient source binding per run. Only its manifest belongs in a report."""
from dataclasses import dataclass

from .coverage import inventory
from .pipeline import _file_patches
from .policy import Policy
from .snapshot import Snapshot, capture


@dataclass
class Workspace:
    policy: Policy
    snapshot: Snapshot
    decisions: dict
    diff: str
    fallback: str

    @classmethod
    def prepare(cls, policy, diff, options, *, github=None, endpoint=""):
        choices = policy.classify(diff)
        fallback = ""
        excluded = {p for p, rule in choices.items() if rule["scope"] == "exclude"}
        restricted = any(d["scope"] == "local" for d in choices.values())
        if excluded or restricted:
            fallback = "policy-local-only"
        if not policy.allows_endpoint(endpoint):
            fallback = "policy-endpoint"
        if policy.paths or policy.rules.get("local_only") or policy.rules.get("exclude"):
            # Never send raw preambles or unparsed text through a path-scoped policy.
            try:
                patches = _file_patches(diff)
                if not choices or set(patches) - choices.keys():
                    fallback = "unresolved-path"
                diff = "".join(value for p, value in patches.items() if p not in excluded)
            except ValueError:
                fallback, diff = "malformed-diff", ""
        scope = options.get("review_scope", {})
        snapshot = capture(policy, diff, scope.get("anchor_sha", options.get("base_sha")),
                           options.get("head_sha"), github=github, merge_base=scope.get("mode") == "full")
        if "source-mismatch" in snapshot.gaps:
            fallback = "source-mismatch"
        return cls(policy, snapshot, choices, diff, fallback)

    def skills(self, requested):
        routed = [choice["skills"] for choice in self.decisions.values()
                  if choice["scope"] == "review" and choice["skills"] is not None]
        return sorted({s for names in routed for s in names}) if routed else requested

    def annotate(self, report, options):
        execution = report.execution
        execution["policy"] = {"version": self.policy.version, "paths": self.decisions}
        execution["snapshot"] = self.snapshot.describe()
        execution["excluded_files"] = {p: "policy" for p, d in self.decisions.items()
                                       if d["scope"] == "exclude"}
        gaps = execution.setdefault("coverage_gaps", [])
        if self.fallback and options.get("mode") == "agentic":
            gaps.append(self.fallback)
            report.run_mode.update(requested="agentic", reason=self.fallback)
        if self.snapshot.mode != "diff":
            gaps.extend(self.snapshot.gaps)
        if "source-mismatch" in gaps:
            execution["failed_files"] = {item["path"]: "source-mismatch" for item in inventory(self.diff)}
            report.findings = []
            report.risk = "unknown"
