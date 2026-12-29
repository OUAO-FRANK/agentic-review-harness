"""One transient source binding per run. Only its manifest belongs in a report."""
from dataclasses import dataclass
from functools import cached_property

from .behavior import confirmed_findings, inspect_change
from .coverage import inventory
from .diagnostics import apply_diagnostics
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
    def prepare(cls, policy, diff, options, *, github=None, endpoint="", cancelled=None):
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
                           options.get("head_sha"), github=github, merge_base=scope.get("mode") == "full",
                           cancelled=cancelled)
        if "source-mismatch" in snapshot.gaps:
            fallback = "source-mismatch"
        return cls(policy, snapshot, choices, diff, fallback)

    @cached_property
    def analysis(self):
        return inspect_change(self.snapshot, self.diff, limit=self.policy.rules.get("max_queries", 64))

    def skills(self, requested):
        routed = [choice["skills"] for choice in self.decisions.values()
                  if choice["scope"] == "review" and choice["skills"] is not None]
        return sorted({s for names in routed for s in names}) if routed else requested

    def annotate(self, report, options):
        execution = report.execution
        execution.setdefault("profile", "local" if report.reviewer == "local-rules" else "classic")
        if "covered_paths" in execution:
            report.files_reviewed = execution["covered_paths"]
        execution["release"] = {**options.get("release", {}), "lane": options.get("release_lane", "stable")}
        execution["policy"] = {"version": self.policy.version, "paths": self.decisions}
        execution["snapshot"] = self.snapshot.describe()
        execution["allow_inline"] = self.policy.rules.get("allow_inline", True)
        execution["excluded_files"] = {p: "policy" for p, d in self.decisions.items()
                                       if d["scope"] == "exclude"}
        gaps = execution.setdefault("coverage_gaps", [])
        if any(c.get("status") == "needs-review" for c in execution.get("candidates", [])):
            if "human-review-required" not in gaps:
                gaps.append("human-review-required")
        if self.fallback and options.get("mode") == "agentic":
            gaps.append(self.fallback)
            report.run_mode.update(requested="agentic", reason=self.fallback)
        if self.snapshot.mode != "diff":
            gaps.extend(self.snapshot.gaps)
            analysis = self.analysis
            execution["behavior"] = analysis
            gaps.extend(analysis["gaps"])
            findings = list(confirmed_findings(analysis, self.snapshot))
            if findings:
                from .adjudication import merge_findings

                matched = {c["evidence_id"] for c in execution.get("candidates", [])
                           if c["status"] == "confirmed" and c.get("evidence_id")}
                for finding in findings:
                    if finding.evidence_refs[0]["evidence_id"] in matched:
                        finding.gate["sources"] = ["behavior", "direct"]
                report.findings = merge_findings(findings + report.findings)
        if "diagnostics" in options:
            apply_diagnostics(report, [d for d in options["diagnostics"]
                                       if d["path"] not in execution["excluded_files"]])
        if "behavior" in execution or "diagnostics" in execution:
            from ..harness import ReviewHarness
            report.risk = ReviewHarness._risk(report.findings)
            count = len(set(report.files_reviewed) | set(execution.get("behavior", {}).get("examined", ())))
            report.summary = ReviewHarness._summary(report.findings, count, report.risk)
        if "source-mismatch" in gaps:
            execution["failed_files"] = {item["path"]: "source-mismatch" for item in inventory(self.diff)}
            report.findings = []
            report.risk = "unknown"
