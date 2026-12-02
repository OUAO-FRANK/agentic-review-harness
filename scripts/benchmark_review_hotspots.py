"""Measure local review planning and evidence checks on deterministic inputs."""

import hashlib
import json
import statistics
import time
from dataclasses import asdict

from evoagent.diff_parser import ParsedDiff
from evoagent.gates import FindingGate
from evoagent.models import ChangedLine, Finding, Severity
from evoagent.review.pipeline import ReviewPipeline
from evoagent.review.planner import ChangePlanner
from evoagent.review.types import ChangedFile, ChangeSet


def measure(run, repeats):
    samples = []
    for _ in range(repeats):
        start = time.perf_counter()
        result = run()
        samples.append(time.perf_counter() - start)
    payload = json.dumps(result, sort_keys=True).encode()
    return {
        "seconds": round(statistics.median(samples), 6),
        "fingerprint": hashlib.sha256(payload).hexdigest()[:16],
    }


def plan_workload(pairs, repeats):
    files = tuple(
        ChangedFile(path, (1,))
        for i in range(pairs)
        for path in (f"src/feature_{i:05}.py", f"tests/test_feature_{i:05}.py")
    )
    planner = ChangePlanner()
    change = ChangeSet("a" * 40, "b" * 40, files)
    return measure(lambda: [asdict(group) for group in planner.plan(change)], repeats)


def gate_workload(line_count, finding_count, repeats):
    path = "src/app.py"
    parsed = ParsedDiff(
        [path], [ChangedLine(path, i, f"value_{i} = 1") for i in range(1, line_count + 1)],
    )
    candidates = [
        Finding(
            "TOTAL", Severity.LOW, "Incorrect total", "Expected a calculated total",
            path, i, f"value_{i} = 1", "", "",
        )
        for i in range(line_count - finding_count + 1, line_count + 1)
    ]
    pipeline, gate = ReviewPipeline(), FindingGate()

    def run():
        _, collaboration, _, result = pipeline.run(
            "", parsed, lambda *_: (candidates, {}, []), gate,
        )
        return {"checks": result.checks, "verdicts": collaboration["falsifier"]}

    return measure(run, repeats)


if __name__ == "__main__":
    print(json.dumps({
        "planner_40_files": plan_workload(20, 7),
        "planner_8000_files": plan_workload(4000, 3),
        "gate_1000_lines_25_findings": gate_workload(1000, 25, 7),
        "gate_50000_lines_3000_findings": gate_workload(50000, 3000, 3),
    }, indent=2))
