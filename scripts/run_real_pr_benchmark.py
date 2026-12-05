"""Validate pinned PR data and run the reproducible local benchmark."""
import argparse
import json
import os
import sys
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", help="Labelled public/historical PR JSONL")
    parser.add_argument("--minimum", type=int, default=300)
    parser.add_argument("--output", type=Path, help="Run the local baseline and save a JSON report")
    parser.add_argument("--offline-fixture", action="store_true", help="Exercise the runner using offline fixtures")
    parser.add_argument("--bootstrap-iterations", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20260819)
    parser.add_argument("--verify-manifest", type=Path, help="Require the prior report's run identity")
    args = parser.parse_args()
    if min(args.minimum, args.bootstrap_iterations) < 1:
        parser.error("--minimum and --bootstrap-iterations must be positive")
    if (args.offline_fixture or args.verify_manifest) and not args.output:
        parser.error("--offline-fixture and --verify-manifest require --output")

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
    if args.verify_manifest:
        previous = json.loads(args.verify_manifest.read_text(encoding="utf-8"))
        if previous.get("manifest") != manifest.to_dict():
            parser.error("benchmark inputs do not match the prior manifest")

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
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    print(args.output)


if __name__ == "__main__":
    main()
