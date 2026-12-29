"""Recompute a paired Flash comparison from frozen PRs and adjudicated comments.

Run python -m scripts.paired_gate pinned.json report.json --root ROOT after adjudication.
Legacy reports can be summarized without originals but cannot authorize promotion.
Only semantic hits count. F = false, T = valid but unlabelled, D = duplicate,
X = out of scope, U = unresolved. An unresolved judgment blocks promotion.
"""

import argparse
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from scripts.compare_pro_flash import FLASH_MODEL
from scripts.flash_triplet import ARMS, FORMAT, digest


def _check_cases(pins, cases):
    if not isinstance(pins, list) or not pins or not isinstance(cases, list) or len(pins) != len(cases):
        raise ValueError("Expected one complete result for every frozen PR")
    expected = {}
    for pin in pins:
        repo = pin["repo"].removeprefix("https://github.com/").lower()
        number = pin["pr_number"]
        url = f"https://github.com/{repo}/pull/{number}"
        if not re.fullmatch(r"[\w-]+/[\w.-]+", repo, re.ASCII) or type(number) is not int or number < 1:
            raise ValueError("Invalid GitHub pull request")
        if url in expected or pin["base"] == pin["head"] or not all(
            re.fullmatch("[a-f0-9]{40}", pin[key]) for key in ("base", "head")
        ):
            raise ValueError(f"{url}: duplicate PR or invalid commit pair")
        expected[url] = pin

    for case in cases:
        url = case["url"].lower()
        pin = expected.pop(url, None)
        if not pin or any(case[key] != pin[key] for key in ("base", "head")):
            raise ValueError(f"{url}: duplicate or unregistered snapshot")
        patch = case["reviewed_sha256"]
        if not re.fullmatch("[a-f0-9]{64}", patch) or pin.get("reviewed_sha256", patch) != patch:
            raise ValueError(f"{url}: invalid patch digest")
        refs = case["references"]
        if (not isinstance(refs, list) or any(type(ref) is not int or ref < 0 for ref in refs)
                or len(set(refs)) != len(refs)):
            raise ValueError(f"{url}: invalid reference set")
    if not any(case["references"] for case in cases):
        raise ValueError("Recall is undefined without eligible references")


def _summarize(cases, arm):
    totals = Counter()
    verdicts = Counter()
    for case in cases:
        label = f"{case['url']} {arm}"
        run = case[arm]
        if (run["status"] != "complete" or run["model"] != FLASH_MODEL
                or run["reviewed_sha256"] != case["reviewed_sha256"]):
            raise ValueError(f"{label}: incomplete run or different model or patch")
        for key in ("ms", "input_tokens", "output_tokens"):
            if type(run[key]) is not int or run[key] <= 0:
                raise ValueError(f"{label}: invalid {key}")
            totals[key] += run[key]

        comments = run["comments"]
        if not isinstance(comments, list) or type(run["raw_count"]) is not int or run["raw_count"] != len(comments):
            raise ValueError(f"{label}: expected one judgment per raw comment")
        remaining = set(case["references"])
        totals["references"] += len(remaining)
        pending = set(range(run["raw_count"]))
        for index, comment in enumerate(comments):
            candidate = comment.get("candidate", index)
            if type(candidate) is not int or candidate not in pending:
                raise ValueError(f"{label}: invalid or repeated candidate index")
            pending.remove(candidate)
            judgment = comment["judgment"]
            if judgment not in ("hit", "F", "T", "D", "X", "U") or not comment["reason"].strip():
                raise ValueError(f"{label}: missing judgment or rationale")
            verdicts[judgment] += 1
            if judgment == "hit":
                ref = comment["reference"]
                if type(ref) is not int or ref not in remaining or type(comment["in_range"]) is not bool:
                    raise ValueError(f"{label}: duplicate or invalid hit")
                remaining.remove(ref)
                totals["exact_location_hits"] += comment["in_range"]

    return {
        "prs": len(cases), "references": totals["references"], "comments": verdicts.total(),
        "counts": dict(verdicts), "hits": verdicts["hit"], "false_positives": verdicts["F"],
        "recall": verdicts["hit"] / totals["references"], "exact_location_hits": totals["exact_location_hits"],
        "mean_seconds": totals["ms"] / (1000 * len(cases)),
        "input_tokens": totals["input_tokens"], "output_tokens": totals["output_tokens"],
        # Same nominal CNY per million tokens as the historical Flash runs, without cache discounts.
        "estimated_cny": (3 * totals["input_tokens"] + 9 * totals["output_tokens"]) / 1_000_000,
    }


def metrics(cases, arm):
    """Diagnostics only. Precision uses decided, in-scope, non-duplicate comments."""
    rows = []
    decisions = Counter()
    for case in cases:
        run = case[arm]
        counts = Counter(c["judgment"] for c in run["comments"])
        decisions.update(counts)
        rows.append({
            "url": case["url"], "references": len(case["references"]), "hits": counts["hit"],
            "quality": run.get("quality"), "attempts_missing_usage": run.get("attempts_missing_usage",
                                                                           run.get("attempts", 1) - 1),
            "false_positives": counts["F"], "comments": len(run["comments"]),
            "exact_location_hits": sum(c.get("in_range", False) for c in run["comments"]),
            "manual_review": run.get("manual_review", 0), "attempts": run.get("attempts", 1),
            "candidates": run.get("candidates", len(run["comments"])),
        })
    refs = sum(row["references"] for row in rows)
    hits = decisions["hit"]
    for row in rows:
        others = refs - row["references"]
        row["recall_without_pr"] = (hits - row["hits"]) / others if others else None
        row["recall"] = row["hits"] / row["references"] if row["references"] else None
    true = hits + decisions["T"]
    decided = true + decisions["F"]
    candidates = sum(row["candidates"] for row in rows)
    attempts = sum(row["attempts"] for row in rows)
    return {
        "per_pr": rows, "attempts": attempts, "success_rate": len(rows) / attempts,
        "pending_prs": sum(row["quality"] == "pending" for row in rows),
        "incomplete_prs": sum(row["quality"] == "incomplete" for row in rows),
        "attempts_missing_usage": sum(row["attempts_missing_usage"] for row in rows),
        "precision": true / decided if decided else None,
        "exact_location_recall": sum(row["exact_location_hits"] for row in rows) / refs if refs else None,
        "manual_review": sum(row["manual_review"] for row in rows),
        "published_pr_fraction": sum(bool(row["comments"]) for row in rows) / len(rows),
        "publishable_rate": decisions.total() / candidates if candidates and arm == "repository" else None,
        "max_reference_share": max(row["references"] for row in rows) / refs if refs else None,
    }


def evaluate(pins, report, *, root=None):
    """Require higher micro recall and no more confirmed false comments than either control."""
    try:
        audited = (root is not None or "format" in report
                   or any("labels_sha256" in pin or "revision" in pin for pin in pins))
        if audited:
            if root is None or report.get("format") != FORMAT:
                raise ValueError("Versioned comparisons require the original run directory")
            from scripts.blind_review import reconstruct
            original = reconstruct(root, pins, report["revision"])
            if digest(original) != digest({k: v for k, v in report.items() if k != "gate"}):
                raise ValueError("Report differs from frozen labels, outputs or grades")
        cases = report["per_case"]
        _check_cases(pins, cases)
        arms = {name: _summarize(cases, name) for name in ARMS}
        if audited:
            for name in ARMS:
                arms[name].update(metrics(cases, name))
    except (AttributeError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return {"passed": False, "reasons": [f"Invalid comparison: {exc}"], "arms": {}}

    reasons = [f"{name}: unresolved judgments" for name, stats in arms.items() if stats["counts"].get("U")]
    ours = arms["repository"]
    if audited and any(case["repository"]["quality"] not in ("complete", "pending") for case in cases):
        reasons.append("repository: incomplete review coverage or invalid responses")
    for baseline in ("single", "ocr3"):
        if ours["hits"] <= arms[baseline]["hits"]:
            reasons.append(f"Recall did not improve over {baseline}")
        if ours["false_positives"] > arms[baseline]["false_positives"]:
            reasons.append(f"More false comments than {baseline}")
    if not audited and not reasons:
        reasons.append("Legacy comparison lacks original inputs and cannot authorize promotion")
    result = {"passed": not reasons, "reasons": reasons, "arms": arms}
    if audited and "gate" in report and digest(result) != digest(report["gate"]):
        return {"passed": False, "reasons": ["Stored score differs from recomputation"], "arms": {}}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pins", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--root", type=Path, help="Original run including checkouts, raw outputs, labels and grades")
    args = parser.parse_args()
    result = evaluate(json.loads(args.pins.read_bytes()), json.loads(args.report.read_bytes()), root=args.root)
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
