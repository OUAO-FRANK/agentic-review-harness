"""Deterministic canary and shadow assignment with automatic rollback."""
import hashlib
import math
import uuid
from typing import Dict, Optional


class ReleaseManager:
    def __init__(self, store, *, local_only=False):
        self.store = store
        self.local_only = local_only

    def configure(self, tenant_id: str, skill_name: str, config: Dict[str, object], *, actor=None) -> dict:
        supported = {"stable_version", "candidate_version", "stable", "candidate", "auto_promote",
                     "canary_percent", "shadow_percent", "min_samples", "max_error_rate",
                     "max_disagreement_rate", "max_candidate_cost_usd"}
        if not isinstance(config, dict) or config.keys() - supported:
            raise ValueError("unexpected deployment options")
        if "stable" in config and "stable_version" not in config:
            raise ValueError("stable_version is required for a stable manifest")
        for key in ("candidate_version", "stable_version", "min_samples"):
            if key in config and (type(config[key]) is not int or not 1 <= config[key] <= 2**31-1):
                raise ValueError(f"{key} must be a positive integer")
        for key in ("max_error_rate", "max_disagreement_rate", "max_candidate_cost_usd"):
            if key in config and (type(config[key]) not in (int, float) or not math.isfinite(config[key])
                                  or config[key] < 0 or (key.endswith("rate") and config[key] > 1)):
                raise ValueError(f"invalid {key}")
        if type(config.get("auto_promote", False)) is not bool:
            raise ValueError("auto_promote must be a boolean")
        for lane in ("stable", "candidate"):
            manifest = config.get(lane, {})
            if (not isinstance(manifest, dict) or manifest.keys() - {"profile","model","max_calls","max_tokens"}
                    or manifest.get("profile", "classic") not in ("classic", "evidence", "local")):
                raise ValueError("invalid review manifest")
            if "model" in manifest and (not isinstance(manifest["model"], str) or not manifest["model"].strip()
                                        or manifest.get("profile") == "local"):
                raise ValueError("invalid model identifier")
            for key in ("max_calls", "max_tokens"):
                if key in manifest and (type(manifest[key]) is not int or manifest[key] < 0):
                    raise ValueError("invalid review budget")
        canary, shadow = config.get("canary_percent", 0), config.get("shadow_percent", 0)
        if type(canary) is not int or type(shadow) is not int or min(canary, shadow) < 0 or canary + shadow > 100:
            raise ValueError("canary_percent and shadow_percent must be integers totaling at most 100")
        if config.get("candidate_version") is None:
            raise ValueError("candidate_version is required")
        return self.store.release_store.configure(tenant_id, skill_name, config, actor=actor,
                                                  local_only=self.local_only)

    def assignment(self, tenant_id: str, skill_name: str, key: str) -> Dict[str, object]:
        deployment = self.store.get_deployment(tenant_id, skill_name)
        if not deployment or deployment["status"] != "running":
            return {"lane": "stable", "shadow": False, "deployment": deployment}
        bucket = int(hashlib.sha256(
            ("%s:%s:%s" % (tenant_id, skill_name, key)).encode("utf-8")
        ).hexdigest()[:8], 16) % 100
        return {
            "lane": "canary" if bucket < deployment["canary_percent"] else "stable",
            "shadow": deployment["canary_percent"] <= bucket < deployment["shadow_percent"] + deployment["canary_percent"],
            "deployment": deployment,
        }

    def plan(self, tenant, key, policy, engine, profile, model):
        choice = self.assignment(tenant, "llm-review", key)
        deployment = choice["deployment"] or {}

        def lane(name):
            spec = deployment.get(name, {})
            selected = spec.get("profile", "local" if engine == "local" else profile)
            if engine == "local" and selected != "local":
                raise ValueError("a local-only service cannot activate a model")
            selected_model = spec.get("model", model) if selected != "local" else ""
            if selected_model != model and selected_model and selected_model not in policy.rules.get("models", []):
                raise ValueError("review model is not allowed by policy")
            return {
                "mode": "local" if selected == "local" else "agentic", "review_profile": selected,
                "release": {"generation": deployment.get("generation"), "version": deployment.get(name+"_version"),
                            "model": selected_model, "profile": selected, "cost_limit": deployment.get("cost_limit"),
                            "limits": {k: spec[k] for k in ("max_calls", "max_tokens") if k in spec}},
            }

        result = lane("candidate" if choice["lane"] == "canary" else "stable")
        result.update(release_lane=choice["lane"], shadow=choice["shadow"])
        if choice["shadow"]:
            result["shadow_task_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "shadow:" + key))
            result["shadow_release"] = lane("candidate")
        return result

    @staticmethod
    def facts(report, cost_limit):
        report = report or {}
        execution = report.get("execution", {})
        coverage = execution.get("coverage", {}).get("status", "unknown")
        cost = execution.get("cost_usd")
        reasons = []
        if coverage not in ("complete", "empty") or execution.get("expired"):
            reasons.append("coverage")
        revision = execution.get("revision", {})
        if cost_limit is not None and (cost is None or cost > cost_limit):
            reasons.append("unpriced" if cost is None else "cost")
        return {"finding_keys": sorted(f.get("gate", {}).get("finding_id", f["rule_id"])
                                       for f in report.get("findings", [])),
                "revision": {k: revision.get(k) for k in ("base_sha", "head_sha", "diff_sha256")},
                "coverage": coverage, "cost_usd": cost, "regressions": reasons,
                "profile": execution.get("profile"), "release": execution.get("release", {})}

    def recent_comparisons(self, tenant):
        """Expose comparison decisions without returning raw review records."""
        results = []
        for row in self.store.list_release_observations(tenant, "llm-review", limit=50):
            left, right = row["primary"], row["candidate"] or {}
            generation = right.get("release", {}).get("generation")
            comparable = bool(generation and left.get("revision") and not left.get("regressions"))
            results.append({
                "task_id": row["task_id"], "created_at": row["created_at"], "generation": generation,
                "comparable": comparable, "disagreement": row["disagreement"] if comparable else None,
                "candidate_failed": bool(row["candidate_failed"]),
                "primary": {k: left.get(k) for k in ("profile", "coverage", "regressions", "cost_usd")},
                "candidate": {k: right.get(k) for k in ("profile", "coverage", "regressions", "cost_usd")},
            })
        return results

    def observe_task(self, task, failed):
        options = task["input"]
        tenant, lane = task["tenant_id"], options.get("release_lane", "stable")
        release = options.get("release", {})
        if lane == "stable" or not release.get("generation"):
            return self.observe(tenant, "llm-review", failed, lane)
        stored = self.store.get(task["id"], tenant)
        candidate = self.facts(stored["report"], release.get("cost_limit"))
        comparison = None
        if lane == "shadow":
            parent = self.store.get(options["shadow_of"], tenant)
            primary = self.facts(parent["report"] if parent else None, None)
            if primary["coverage"] == "empty":
                primary["regressions"].append("empty-baseline")
            if not primary["revision"]["diff_sha256"] or primary["revision"] != candidate["revision"]:
                primary["regressions"].append("input-mismatch")
            left, right = set(primary["finding_keys"]), set(candidate["finding_keys"])
            difference = len(left ^ right)/max(len(left | right), 1)
            comparison = (primary, candidate, lane, difference)
        result = self.store.release_store.observe(
            tenant, "llm-review", failed or bool(candidate["regressions"]), generation=release["generation"],
            task_id=task["id"], comparison=comparison,
        )
        if result and result["status"] == "rolled_back" and result["generation"] == release["generation"]:
            self.store.create_alert(tenant, "rollout:llm-review", "critical", "Review rollout was rolled back.")
        return result

    def observe(
        self, tenant_id: str, skill_name: str, failed: bool,
        lane: str = "canary",
    ) -> Optional[dict]:
        if lane != "canary":
            return self.store.get_deployment(tenant_id, skill_name)
        result = self.store.record_deployment_result(tenant_id, skill_name, failed)
        if result and result["status"] == "rolled_back":
            self.store.create_alert(
                tenant_id, "rollout:%s" % skill_name, "critical",
                "Canary %s was automatically rolled back after exceeding its error budget." % skill_name,
            )
        return result

    def observe_shadow(
        self, tenant_id: str, skill_name: str, task_id: str, lane: str,
        primary: Dict[str, object], candidate: Optional[Dict[str, object]],
        candidate_failed: bool = False,
    ) -> Optional[dict]:
        primary_keys = set(primary.get("finding_keys", []))
        candidate_keys = set((candidate or {}).get("finding_keys", []))
        union = primary_keys | candidate_keys
        disagreement = len(primary_keys ^ candidate_keys) / len(union) if union else 0.0
        result = self.store.record_shadow_observation(
            tenant_id, skill_name, task_id, lane, primary, candidate,
            disagreement, candidate_failed,
        )
        if result and result["status"] == "promoted":
            self.store.create_alert(
                tenant_id, "rollout-promoted:%s" % skill_name, "info",
                "Candidate %s was automatically promoted after shadow verification." % skill_name,
            )
        return result
