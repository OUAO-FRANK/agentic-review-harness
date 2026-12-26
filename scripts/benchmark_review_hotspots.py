"""Measure local review, scoring, and task history hotspots."""

import hashlib
import json
import statistics
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from diffledger.evaluation.scoring import one_to_one_match
from evoagent.context_manager import estimate_tokens
from evoagent.diff_parser import ParsedDiff
from evoagent.gates import FindingGate
from evoagent.models import ChangedLine, Finding, Severity
from evoagent.review.context import ContextBuilder
from evoagent.review.pipeline import ReviewPipeline
from evoagent.review.planner import ChangePlanner
from evoagent.review.types import ChangedFile, ChangeSet, ReviewGroup
from evoagent.store import TaskStore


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


def _build_context(path, source, added_lines, token_budget, repeats):
    changed = ChangedFile(path, added_lines)
    change = ChangeSet("a" * 40, "b" * 40, (changed,))
    group = ReviewGroup.from_paths(change, (path,), "benchmark", token_budget=token_budget)
    with TemporaryDirectory() as directory:
        (Path(directory) / path).write_text(source, encoding="utf-8")
        builder = ContextBuilder(directory, change)
        return measure(lambda: asdict(builder.build(group)), repeats)


def context_workload(symbol_count, repeats):
    source = "import math as calc\n" + "".join(
        f"def handler_{index}(value):\n    return calc.floor(value)\n\n"
        for index in range(symbol_count)
    )
    return _build_context("module.py", source, tuple(range(3, 3 * symbol_count + 1, 3)), 2400, repeats)


def changed_lines_workload(line_count, token_budget, repeats):
    source = "".join(f"value_{index} = {index}\n" for index in range(line_count))
    return _build_context("values.txt", source, tuple(range(1, line_count + 1)), token_budget, repeats)


def token_estimate_workload(repeats):
    text = "+result = calculate_total(items)\n" * 3200
    return measure(lambda: [estimate_tokens(text) for _ in range(20)], repeats)


def task_history_workload(task_count, repeats):
    with TemporaryDirectory() as directory:
        store = TaskStore(str(Path(directory) / "history.db"))
        ids = [f"task-{index:06}" for index in range(task_count)]
        with store._connection() as conn:
            conn.executemany(
                "INSERT INTO tasks(id,state,repository,input_json,created_at,updated_at,tenant_id) "
                "VALUES(?,'SUCCESS','demo/project','{}','2026-01-01','2026-01-01','bench')",
                ((task_id,) for task_id in ids),
            )
            conn.executemany(
                "INSERT INTO trace_events(task_id,step,state,message,created_at) "
                "VALUES(?,?,'REVIEWING','review step','2026-01-01')",
                ((task_id, step) for task_id in ids for step in range(8)),
            )
            conn.executemany(
                "INSERT INTO agent_messages(task_id,sender,recipient,kind,correlation_id,content_json,created_at) "
                "VALUES(?,'lead','worker','request','id','{}','2026-01-01')",
                ((task_id,) for task_id in ids for _ in range(4)),
            )
        return measure(lambda: store.get(ids[-1], "bench"), repeats)


def scoring_workload(finding_count, repeats):
    path = "src/app.py"
    lines = range(1, 10 * finding_count, 10)
    predictions = [
        Finding("TOTAL", Severity.LOW, "Incorrect total", "Expected a calculated total",
                path, line, "total = 1", "", "")
        for line in lines
    ]
    expected = [
        {"path": path, "start_line": line, "end_line": line, "rule_id": "TOTAL"} for line in lines
    ]
    return measure(lambda: [asdict(match) for match in one_to_one_match(expected, predictions)], repeats)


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
        "context_40_symbols": context_workload(40, 7),
        "context_8000_symbols": context_workload(8000, 3),
        "context_12000_lines_8000_tokens": changed_lines_workload(12000, 8000, 3),
        "context_12000_lines_200000_tokens": changed_lines_workload(12000, 200000, 3),
        "token_estimation_ascii_20_calls": token_estimate_workload(7),
        "task_history_40_tasks": task_history_workload(40, 15),
        "task_history_160000_tasks": task_history_workload(160_000, 15),
        "scoring_16_findings": scoring_workload(16, 15),
        "scoring_2000_findings": scoring_workload(2_000, 3),
        "gate_1000_lines_25_findings": gate_workload(1000, 25, 7),
        "gate_50000_lines_3000_findings": gate_workload(50000, 3000, 3),
    }, indent=2))
