"""Run identities and PR-level confidence intervals for benchmark artifacts."""

import hashlib
import json
import random
import re
from dataclasses import asdict, dataclass
from pathlib import Path

_SHA = re.compile(r"[0-9a-f]{40}")
_REPOSITORY = re.compile(r"[\w-]+/[\w.-]+", re.ASCII)


@dataclass(frozen=True)
class BenchmarkManifest:
    dataset_sha256: str
    dataset_kind: str
    reviewer: str
    implementation_sha256: str
    line_tolerance: int
    bootstrap_iterations: int
    bootstrap_seed: int
    minimum_cases: int = 300

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict:
        return {**asdict(self), "fingerprint": self.fingerprint}


def validate_pinned_cases(cases):
    seen = set()
    splits = {}
    for case in cases:
        source = case.get("source") or {}
        repository, number = case["repository"], case["pull_request"]
        base, head = source.get("base_sha"), source.get("head_sha")
        label = source.get("label_reference")
        if (
            not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository)
            or any(part in {".", ".."} for part in repository.split("/"))
            or type(number) is not int or number < 1
        ):
            raise ValueError(f"Case {case['id']} must identify a repository and PR number")
        if (
            not all(isinstance(sha, str) and _SHA.fullmatch(sha) for sha in (base, head))
            or base == head or not isinstance(label, str) or not label.strip()
        ):
            raise ValueError(f"Case {case['id']} requires distinct pinned SHAs and label_reference")
        if any(type(item.get("should_comment")) is not bool for item in case["expected_findings"]):
            raise ValueError(f"Case {case['id']} requires boolean should_comment labels")
        if (
            source.get("kind") == "public-github-pr"
            and str(source.get("public_url", "")).lower() != f"https://github.com/{repository.lower()}/pull/{number}"
        ):
            raise ValueError(f"Case {case['id']} requires its public GitHub PR URL")
        key = (repository.lower(), number)
        if key in seen:
            raise ValueError(f"Case {case['id']} duplicates a PR already in the benchmark")
        split = case["split"]
        if splits.setdefault(key[0], split) != split:
            raise ValueError(f"Case {case['id']} shares a repository across splits")
        seen.add(key)


def implementation_fingerprint(root: Path) -> str:
    paths = (
        *root.glob("evoagent/**/*.py"), *root.glob("diffledger/**/*.py"),
        root / "scripts/run_real_pr_benchmark.py", root / "requirements.txt",
    )
    digest = hashlib.sha256()
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).digest())
    return digest.hexdigest()


def bootstrap_intervals(cases, *, iterations, seed):
    """Resample whole PRs and estimate percentile intervals for micro scores."""
    if iterations < 1 or not cases:
        raise ValueError("bootstrap requires cases and a positive iteration count")
    rows = [(item["tp"], item["fp"], item["fn"]) for item in cases]
    rng = random.Random(seed)
    scores = {"precision": [], "recall": [], "f1": []}
    for _ in range(iterations):
        sampled = rng.choices(rows, k=len(rows))
        tp, fp, fn = map(sum, zip(*sampled, strict=True))
        scores["precision"].append(tp / (tp + fp) if tp + fp else 0.0)
        scores["recall"].append(tp / (tp + fn) if tp + fn else 0.0)
        scores["f1"].append(2 * tp / (2 * tp + fp + fn) if tp + fp + fn else 0.0)
    intervals = {}
    for metric, values in scores.items():
        values.sort()
        upper = len(values) - 1
        intervals[metric] = [round(values[int(upper * p)], 4) for p in (0.025, 0.975)]
    return intervals
