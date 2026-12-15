"""Validate pinned PR data and run the reproducible local benchmark."""
import argparse
import json
import os
import sys
from copy import deepcopy
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from diffledger.evaluation.benchmark import (
    ProductionEvaluationHarness,
    validate_real_dataset,
)
from diffledger.evaluation.experiments import AccuracyExperimentSuite
from diffledger.evaluation.manifest import (
    BenchmarkManifest,
    bootstrap_intervals,
    implementation_fingerprint,
    validate_pinned_cases,
)
from diffledger.evaluation.scoring import load_jsonl


def _stable_result_json(artifact: dict) -> str:
    """Compare the local-rule evidence with measured wall-time fields omitted."""
    evidence = deepcopy(artifact)
    report = evidence["report"]
    report.pop("duration_seconds", None)
    for metrics in (report["metrics"], *report["by_split"].values()):
        metrics.pop("latency_ms", None)
        metrics.pop("average_latency_ms_per_pr", None)
    for case in report["case_results"]:
        case.pop("latency_ms", None)
    return json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", help="Labelled public/historical PR JSONL")
    parser.add_argument("--minimum", type=int, default=300)
    parser.add_argument("--output", type=Path, help="Run the local baseline and save a JSON report")
    parser.add_argument("--offline-fixture", action="store_true", help="Exercise the runner using offline fixtures")
    parser.add_argument("--bootstrap-iterations", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20260819)
    verification = parser.add_mutually_exclusive_group()
    verification.add_argument("--verify-manifest", type=Path, help="Require the prior report's run identity")
    verification.add_argument("--verify-results", type=Path, help="Require matching inputs and reproducible results")
    args = parser.parse_args()
    reference = args.verify_results or args.verify_manifest
    if min(args.minimum, args.bootstrap_iterations) < 1:
        parser.error("--minimum and --bootstrap-iterations must be positive")
    if (args.offline_fixture or reference) and not args.output:
        parser.error("--offline-fixture and verification options require --output")

    cases = sorted(load_jsonl(args.dataset), key=lambda item: str(item["id"]))
    readiness = validate_real_dataset(cases, args.minimum)
    if args.offline_fixture:
        if readiness["source_kinds"] != ["offline-fixture"]:
            parser.error("--offline-fixture accepts only datasets marked offline-fixture")
    else:
        validate_pinned_cases(cases)
        if not readiness["ready"]:
            print(json.dumps(readiness, ensure_ascii=False, indent=2, sort_keys=True))
            raise SystemExit(2)
    if not args.output:
        print(json.dumps(readiness, ensure_ascii=False, indent=2, sort_keys=True))
        return

    manifest = BenchmarkManifest(
        dataset_sha256=readiness["dataset_sha256"],
        dataset_kind="offline-fixture" if args.offline_fixture else "real-pr",
        reviewer="local-and-context-rules",
        implementation_sha256=implementation_fingerprint(Path(ROOT)),
        line_tolerance=2,
        bootstrap_iterations=args.bootstrap_iterations,
        bootstrap_seed=args.seed,
        minimum_cases=args.minimum,
    )
    previous_results = None
    if reference:
        try:
            previous = json.loads(reference.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            parser.error(f"could not read prior report: {exc}")
        if not isinstance(previous, dict) or previous.get("manifest") != manifest.to_dict():
            parser.error("benchmark inputs do not match the prior manifest")
        if args.verify_results:
            try:
                previous_results = _stable_result_json(previous)
            except (AttributeError, KeyError, TypeError, ValueError):
                parser.error("prior report has invalid benchmark results")

    harness = ProductionEvaluationHarness(line_tolerance=manifest.line_tolerance)
    report = harness.run(AccuracyExperimentSuite.controlled_reviewer(), cases, manifest.reviewer)
    for case, result in zip(cases, report["case_results"], strict=True):
        source = case.get("source") or {}
        result["revision"] = {
            key: source[key] for key in ("base_sha", "head_sha", "public_url", "label_reference")
            if key in source
        }
    artifact = {
        "schema_version": 1,
        "execution_mode": "local-rules",
        "manifest": manifest.to_dict(),
        "readiness": readiness,
        "pr_bootstrap_ci95": bootstrap_intervals(
            report["case_results"], iterations=manifest.bootstrap_iterations, seed=manifest.bootstrap_seed,
        ),
        "report": report,
    }
    if previous_results is not None and _stable_result_json(artifact) != previous_results:
        parser.error("benchmark results do not match the prior report")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    print(args.output)


if __name__ == "__main__":
    main()
