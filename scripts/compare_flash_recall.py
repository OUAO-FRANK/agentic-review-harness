"""Compare single-pass and repository review on pinned public PRs using Flash only."""

import argparse
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from diffledger.evaluation.benchmark import SingleModelReviewer
from diffledger.evaluation.scoring import one_to_one_match
from evoagent.diff_parser import parse_unified_diff
from evoagent.review.recall import review_contracts
from evoagent.telemetry import ExecutionLedger
from scripts.benchmark_public_reviews import INDEX, load_pilot
from scripts.compare_pro_flash import FLASH_MODEL, XFYunChat


MANIFESTS = {
    name: INDEX.with_name(f"reviewbench_flash_{name}.json")
    for name in ("recall", "confirm", "holdback", "repository", "replay", "chains", "proof")
}


MANIFESTS["regression"] = INDEX.with_name("reviewbench_pro_flash_confirm.json")
HISTORICAL = INDEX.parents[1] / "docs" / "validation" / "pro-flash-paired.json"


def regression_coverage(case, row, previously_found):
    """Follow each historical miss through review. Locations cannot establish semantic recall."""
    drafts = row["trace"]["drafts"]
    votes = {v["index"] for v in row["trace"]["decisions"] if v["verdict"] == "supported"}
    published = {p["reference"] for p in row["positions"]}
    audit = []
    for ref, gold in zip(case["source"]["label_indices"], case["expected_findings"], strict=True):
        if ref in previously_found:
            continue
        same_file = [i for i, draft in enumerate(drafts) if draft["path"] == gold["path"]]
        same_range = [i for i in same_file if gold["start_line"] <= drafts[i]["line"] <= gold["end_line"]]
        audit.append({
            "reference": ref, "in_file": same_file, "in_range": same_range,
            "supported": sorted(votes.intersection(same_range)), "published_position": ref in published,
        })
    return audit


def review(case, chat, arm, *, checkout=None):
    data = {k: case[k] for k in ("id", "repository", "pull_request", "diff")}
    started = time.perf_counter()
    if arm == "single":
        reviewer = SingleModelReviewer("single-llm", chat, 3200, 180)
        findings = reviewer.review_case(data, parse_unified_diff(data["diff"]))
        calls = reviewer.evaluation_execution()["model_call_log"]
        trace = {}
    elif arm in {"contracts", "repository"}:
        ledger = ExecutionLedger("agentic")
        revision = {}
        if arm == "repository":
            if not checkout:
                raise ValueError("Repository review requires a pinned checkout")
            revision = {
                "repository_root": checkout, "base_sha": case["source"]["base_sha"],
                "head_sha": case["source"]["head_sha"],
            }
        findings, trace = review_contracts(data["diff"], chat, ledger, **revision)
        calls = ledger.summary()["model_call_log"]
    else:
        raise ValueError("Unknown review arm")
    ms = round((time.perf_counter() - started) * 1000)
    if arm != "single" and not calls and not parse_unified_diff(data["diff"]).added_lines:
        return {"ms": ms, "usage": [], "trace": trace, "findings": [], "positions": []}
    if not calls or any(
        not c["ok"] or c["model"] != FLASH_MODEL or not c["input_tokens"] or not c["output_tokens"]
        for c in calls
    ):
        raise ValueError("Incomplete Flash execution")
    return {
        "ms": ms, "usage": calls, "trace": trace,
        "findings": [finding.to_dict() for finding in findings],
        "positions": positions(case, findings),
    }


def positions(case, findings):
    matches = one_to_one_match(case["expected_findings"], findings, line_tolerance=0)
    return [
        {"candidate": m.predicted_index, "reference": case["source"]["label_indices"][m.expected_index]}
        for m in matches
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", choices=MANIFESTS, default="holdback")
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repositories", type=Path, help="Directory of clean head checkouts named by case ID")
    args = parser.parse_args()
    if args.sample in ("repository", "regression", "replay", "chains", "proof") and not args.repositories:
        parser.error("Use --repositories for the repository comparison")
    key = os.environ.get("HZY_API_KEY")
    if not key:
        parser.error("Set HZY_API_KEY in the process environment")
    if args.output.exists():
        parser.error("Use a new output file")
    chat = XFYunChat(key, FLASH_MODEL)
    cases = load_pilot(args.cache, manifest=MANIFESTS[args.sample])
    known = {}
    if args.sample == "regression":
        for prior in json.loads(HISTORICAL.read_bytes())["cases"]:
            known[prior["id"]] = {item["semantic_reference"] for item in prior["comments"]
                                  if item["audit"] == "reference"}
        if sum(len(c["expected_findings"]) - len(known[c["id"]]) for c in cases) != 89:
            raise ValueError("Unexpected historical case count")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf8") as out:
        for index, case in enumerate(cases):
            row = {"id": case["id"], "references": case["source"]["label_indices"]}
            paired = "repository" if args.repositories else "contracts"
            checkout = args.repositories / case["id"] if args.repositories else None
            arms = ["single", paired]
            if args.sample in ("replay", "chains", "proof"):
                # The paired run excluded generated distribution bundles in every arm.
                if checkout is None or not checkout.is_dir():
                    raise ValueError("No repository at the pinned case path")
                source = case["source"]
                raw = subprocess.check_output([
                    "git", "-C", str(checkout), "diff", "--no-ext-diff", "--no-textconv",
                    source["base_sha"], source["head_sha"], "--", ".", ":(exclude)dist/**",
                ], timeout=45)
                case = dict(case, diff=raw.decode("utf8"))
                row["reviewed_sha256"] = hashlib.sha256(raw).hexdigest()
                if index % 2:
                    arms.reverse()
            for arm in ([paired] if known else arms):
                row[arm] = review(case, chat, arm, checkout=checkout)
            if known:
                row["misses"] = regression_coverage(case, row[paired], known[case["id"]])
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()
            print(case["id"], len(row[paired]["positions"]))


if __name__ == "__main__":
    main()
