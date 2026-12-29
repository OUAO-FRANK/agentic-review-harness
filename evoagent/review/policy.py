"""Operator policy. Pull request contents can never select a checkout or relax a rule."""
from dataclasses import dataclass
from fnmatch import fnmatchcase
from hashlib import sha256
import json
import math
from pathlib import Path


_LISTS = {"skills", "exclude", "local_only", "model_endpoints", "models"}
CAPACITY = {"tenant_concurrency", "repository_concurrency", "reviews_per_minute",
            "repository_reviews_per_minute"}
_LIMITS = CAPACITY | {"retention_days", "max_tokens", "max_calls", "max_cost_usd",
           "tenant_cost_per_day", "repository_cost_per_day", "max_queries"}
_FLAGS = {"allow_export", "allow_repair", "allow_inline", "allow_checks", "allow_comments"}


def _check(data, keys):
    if not isinstance(data, dict) or data.keys() - keys:
        raise ValueError(f"unexpected policy structure, accepted keys are {sorted(keys)}")


def _rules(data):
    _check(data, _LISTS | _LIMITS | _FLAGS)
    for key, value in data.items():
        if key in _LISTS:
            if not isinstance(value, list) or not all(isinstance(s, str) and s.strip() for s in value):
                raise ValueError(f"{key} must be a list of nonempty strings")
        elif key in CAPACITY:
            if type(value) is not int or not 0 < value <= 2**31-1:
                raise ValueError(f"{key} must be a positive integer")
        elif key in _FLAGS:
            if type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")
        elif (type(value) not in (int, float) or not math.isfinite(value) or value < 0
              or (type(value) is float and "cost" not in key)):
            raise ValueError(f"{key} must be a non-negative limit")


def valid_path(path):
    return (bool(path) and "\\" not in path and ":" not in path
            and all(p not in ("", ".", "..") for p in path.split("/"))
            and all(ord(c) >= 32 for c in path))


@dataclass(frozen=True)
class Policy:
    tenant: str
    repository: str
    checkout: str
    rules: dict
    paths: list
    version: str

    def decision(self, path):
        matched = []
        scope = "review" if valid_path(path) else "exclude"
        skills = self.rules.get("skills")
        for key, restriction in (("local_only", "local"), ("exclude", "exclude")):
            for pattern in self.rules.get(key, []):
                if fnmatchcase(path, pattern):
                    matched.append(key + ":" + pattern)
                    scope = restriction
        for entry in self.paths:
            if fnmatchcase(path, entry["match"]):
                matched.append(entry["match"])
                skills = entry.get("skills", skills)
                if (restriction := entry.get("scope")) and scope != "exclude":
                    scope = restriction
        return {"scope": scope, "skills": skills, "matched": matched}

    def classify(self, diff):
        from .coverage import inventory

        result = {}
        for entry in inventory(diff):
            path = entry.get("path", "")
            choice = self.decision(path)
            old = entry.get("previous")
            for previous in (self.decision(old) if old else None, result.get(path)):
                if previous:
                    choice["matched"] += previous["matched"]
                    if previous["scope"] == "exclude" or choice["scope"] == "review":
                        choice["scope"] = previous["scope"]
            result[path] = choice
        return result

    def allows_endpoint(self, endpoint):
        allow = self.rules.get("model_endpoints")
        return allow is None or endpoint.rstrip("/") in {value.rstrip("/") for value in allow}


class Policies:
    def __init__(self, data):
        _check(data, {"defaults", "tenants"})
        self.defaults = data.get("defaults", {})
        _rules(self.defaults)
        self.scoped = bool(self.defaults.keys() & CAPACITY)
        self.tenants = data.get("tenants", {})
        if not isinstance(self.tenants, dict):
            raise ValueError("tenants must be an object")
        for tenant in self.tenants.values():
            _check(tenant, {"rules", "repositories"})
            _rules(tenant.get("rules", {}))
            self.scoped |= bool(tenant.get("rules", {}).keys() & CAPACITY)
            repositories = tenant.get("repositories", {})
            if not isinstance(repositories, dict):
                raise ValueError("repositories must be an object")
            for name, repo in repositories.items():
                if name != name.lower():
                    raise ValueError("repository keys must be lowercase")
                _check(repo, {"checkout", "rules", "paths"})
                if "checkout" in repo and (not isinstance(repo["checkout"], str)
                                           or not Path(repo["checkout"]).is_absolute()):
                    raise ValueError("checkout must be absolute")
                _rules(repo.get("rules", {}))
                self.scoped |= bool(repo.get("rules", {}).keys() & CAPACITY)
                if not isinstance(repo.get("paths", []), list):
                    raise ValueError("paths must be a list")
                for entry in repo.get("paths", []):
                    _check(entry, {"match", "scope", "skills"})
                    if not isinstance(entry.get("match"), str) or not entry["match"]:
                        raise ValueError("missing path pattern")
                    if entry.get("scope", "local") not in ("local", "exclude"):
                        raise ValueError("a directory can only restrict access")
                    if "skills" in entry:
                        _rules({"skills": entry["skills"]})

    @classmethod
    def load(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8")) if path else {})

    def resolve(self, tenant_id, repository):
        name = repository.lower()
        tenant = self.tenants.get(tenant_id, {})
        repo = tenant.get("repositories", {}).get(name, {})
        merged = {}
        for level in (self.defaults, tenant.get("rules", {}), repo.get("rules", {})):
            for key, value in level.items():
                if key in ("exclude", "local_only"):
                    merged[key] = merged.get(key, []) + value
                elif key in ("models", "model_endpoints") and key in merged:
                    merged[key] = [s for s in value if s in merged[key]]
                elif key in _LIMITS and key in merged:
                    merged[key] = min(merged[key], value)
                elif key in _FLAGS and key in merged:
                    merged[key] = merged[key] and value
                else:
                    merged[key] = value
        root = repo.get("checkout", "")
        paths = repo.get("paths", [])
        canonical = json.dumps([tenant_id, name, root, merged, paths], sort_keys=True)
        return Policy(tenant_id, name, root, merged, paths, sha256(canonical.encode()).hexdigest())
