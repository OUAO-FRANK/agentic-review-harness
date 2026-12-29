"""Replay historic discovery and challenge routing with empty model replies, entirely offline.

Run with --chains and --proof pointing at the two archived runs. Each cache
contains pinned.json, <case>.json labels and repos/<case> at its clean head.
The proof cache also contains <case>.repository and <case>.history traces.
Use --replay for the earlier paired Git run. --older supplies the regression
checkouts and --older-cache their original public patches and label snapshots.
Request coverage, proposal routing and old draft overlap are diagnostics, never recall.
"""

import argparse
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from evoagent.diff_parser import parse_unified_diff
from evoagent.review.recall import review_contracts
from scripts.benchmark_public_reviews import INDEX, build_case, checked_bytes


# Historical reference -> precise changed statement and the expected investigation.
HISTORY = {
    "CommunityToolkit_Maui_3181-1e8d2e2f": {6: (175, "overlap")},
    "superhighfives_pika_200-b227aff0": {
        4: (161, "empty"), 5: (136, "overwrite"), 6: (81, "allocation"), 7: (45, "identical"),
    },
}


class Capture:
    def __init__(self):
        self.requests = []
        self.challenges = []

    def complete_json(self, role, system, user, ledger, max_tokens):
        if role == "contract-challenge":
            self.challenges.append(json.loads(user))
            return {"decisions": []}
        if role != "behavior-reviewer":
            raise ValueError(f"Unexpected role for empty drafts: {role}")
        self.requests.append(user)
        return {"findings": []}


def routed(rows, requests):
    """Match complete numbered source lines only, excluding checklist and evidence mentions."""
    expected = {f"A{i}": row.content for i, row in enumerate(rows, 1)}
    hits = defaultdict(list)
    for i, request in enumerate(requests):
        for line in request.split("\n"):
            match = re.fullmatch(r"(A\d+) \+(.*)", line)
            if match and expected.get(match[1]) == match[2]:
                hits[match[1]].append(i)
    return hits


def capture(cache, key, revision, digest, *, raw=None):
    checkout = cache / "repos" / key
    if raw is None:
        raw = subprocess.check_output([
            "git", "-C", str(checkout), "diff", "--no-ext-diff", "--no-textconv",
            revision["base"], revision["head"], "--", ".", ":(exclude)dist/**",
        ], timeout=45)
    diff = checked_bytes(raw, digest).decode()
    client = Capture()
    findings, _ = review_contracts(diff, client, None, behavioral=True, repository_root=checkout,
                                   base_sha=revision["base"], head_sha=revision["head"])
    return diff, client.requests, client.challenges, len(findings)


def challenge_coverage(challenges, row, topic):
    """Match the exact statement and path check, then resolve its own source IDs in the same batch."""
    proposed = False
    for batch in challenges:
        for claim in batch["proposals"]:
            if (claim["path"], claim["line"], claim["evidence"]) != (row.path, row.line, row.content):
                continue
            if not any(check["kind"] == topic for check in claim.get("path_checks", ())):
                continue
            proposed = True
            for name in claim.get("check_sources", ()):
                source = batch["sources"].get(name)
                if source and source[2].strip() and source[2].strip() != row.content.strip():
                    if name.startswith("D") or (source[0], source[1]) != (row.path, row.line):
                        return True, True
    return proposed, False


def score(case, requests, drafts, *, missed=None, challenges=(), published=0):
    from evoagent.review.behavior import focus

    rows = parse_unified_diff(case["diff"]).added_lines
    positions = {f"A{i}": (row.path, row.line) for i, row in enumerate(rows, 1)}
    if any(positions.get(d["anchor"]) != (d["path"], d["line"]) for d in drafts):
        raise ValueError(f"Draft trace belongs to a different patch: {case['id']}")
    received = routed(rows, requests)
    targets = HISTORY.get(case["id"])
    references = []
    if missed is not None and not missed.issubset(case["source"]["label_indices"]):
        raise ValueError(f"Unknown reference in historical misses for {case['id']}")
    for ref, gold in zip(case["source"]["label_indices"], case["expected_findings"], strict=True):
        if (targets and ref not in targets) or (missed is not None and ref not in missed):
            continue
        path = gold["path"]
        low, high = gold["start_line"], gold["end_line"]
        anchors = {f"A{i}": row for i, row in enumerate(rows, 1)
                   if row.path == path and low <= row.line <= high}
        old = [i for i, d in enumerate(drafts) if d["path"] == path and low <= d["line"] <= high]
        missing = [a for a in anchors if not received[a]]
        repeated = [a for a in anchors if len(received[a]) > 1]
        item = dict(reference=ref, path=path, interval=[low, high], old_drafts=old,
                    anchors=len(anchors), missing=missing, repeated=repeated,
                    requests=sorted({i for a in anchors for i in received[a]}))
        if targets:
            number, topic = targets[ref]
            key = next((a for a, row in anchors.items() if row.line == number), None)
            hint = focus(anchors[key].content) if key else ""
            present = hint.startswith(topic + ":") and any(
                f"{key} {hint}" in requests[i].split("\n") for i in received[key]
            )
            evidence = any(f"{key} {topic} evidence [" in requests[i] for i in received[key])
            proposed, sourced = challenge_coverage(challenges, anchors[key], topic) if key else (False, False)
            item.update(challenge_proposed=proposed, challenge_sourced=sourced)
            item.update(topic=topic, line=number, anchor=key, focus_delivered=present, path_evidence=evidence)
        references.append(item)
    return dict(id=case["id"], calls=len(requests), added_lines=len(rows), references=references,
                challenge_calls=len(challenges), published_with_empty_votes=published)


def replay(cache, proof, name):
    manifest = json.loads(INDEX.with_name(f"reviewbench_flash_{name}.json").read_bytes())
    files = INDEX.parents[1] / "docs" / "validation"
    report = {"chains": "chain-pairs", "proof": "proof-pairs", "replay": "replay-flash-pairs"}[name]
    prior = json.loads((files / f"{report}.json").read_bytes())
    pins = prior["per_case"] if name == "replay" else json.loads((cache / "pinned.json").read_bytes())
    pins = {rev["head"]: rev for rev in pins}
    cases = []
    for run in prior["per_case"]:
        key = run["id"]
        if name == "chains" and key not in HISTORY:
            continue
        rev = pins[run["head"]]
        if rev["base"] != run["base"]:
            raise ValueError(f"Unexpected base for {key}")
        digest = run.get("git_diff_sha256") or run.get("reviewed_sha256") or run["diff_sha256"]
        diff, requests, challenges, published = capture(cache, key, rev, digest)

        # Never pass the labels, their positions, previous findings or topic checks into capture.
        labels = checked_bytes((cache / f"{key}.json").read_bytes(), manifest["samples"][key]["labels_sha256"])
        case = build_case(json.loads(labels), diff, manifest["revision"], split="holdout")
        source = case["source"]
        if case["id"] != key or (source["base_sha"], source["head_sha"]) != (rev["base"], rev["head"]):
            raise ValueError(f"Wrong label snapshot for {key}")
        suffix = "history" if name == "chains" else "repository"
        trace = json.loads((proof / f"{key}.{suffix}").read_bytes())["trace"]
        cases.append(score(case, requests, trace["drafts"], challenges=challenges, published=published))

    return summarize(cases)


def replay_older(cache, snapshots):
    """Use original HTTP diff bytes: early shallow checkouts only contain the head."""
    manifest = json.loads(INDEX.with_name("reviewbench_pro_flash_confirm.json").read_bytes())
    prior = json.loads((INDEX.parents[1] / "docs/validation/repository-regression.json").read_bytes())
    missed = defaultdict(set)
    for entry in prior["previously_missed"]:
        missed[entry["id"]].add(entry["reference"])
    cases = []
    for run in prior["public_cases"]:
        key = run["id"]
        hashes = manifest["samples"][key]
        record = json.loads(checked_bytes((snapshots / f"{key}.json").read_bytes(), hashes["labels_sha256"]))
        revision = {field: record["pr"][field] for field in ("base", "head")}
        if record["pr_key"] != key or revision["head"] != run["head"]:
            raise ValueError(f"Incorrect regression snapshot for {key}")
        raw = (snapshots / f"{key}.diff").read_bytes()
        diff, requests, challenges, published = capture(cache, key, revision, hashes["diff_sha256"], raw=raw)
        case = build_case(record, diff, manifest["revision"], split="holdout")
        drafts = json.loads((cache / f"{key}.regression31").read_bytes())["trace"]["drafts"]
        if len(drafts) != run["drafts"]:
            raise ValueError(f"Unexpected draft count for {key}")
        cases.append(score(case, requests, drafts, missed=missed[key], challenges=challenges, published=published))
    return summarize(cases)


def summarize(cases):
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("Duplicate historical PR")
    rows = [row for case in cases for row in case["references"]]
    targets = [row for row in rows if "topic" in row]
    return dict(
        cases=cases, references=len(rows), old_draft_overlap=sum(bool(r["old_drafts"]) for r in rows),
        any_source_delivered=sum(bool(r["requests"]) for r in rows),
        all_source_once=sum(bool(r["anchors"]) and not r["missing"] and not r["repeated"] for r in rows),
        missing_lines=sum(len(r["missing"]) for r in rows),
        repeated_lines=sum(len(r["repeated"]) for r in rows),
        path_evidence=sum(r.get("path_evidence", False) for r in rows),
        challenge_proposed=sum(r["challenge_proposed"] for r in targets) if targets else None,
        challenge_sourced=sum(r["challenge_sourced"] for r in targets) if targets else None,
        published_with_empty_votes=sum(case["published_with_empty_votes"] for case in cases),
        focus_delivered=sum(r["focus_delivered"] for r in targets) if targets else None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chains", type=Path, required=True)
    parser.add_argument("--proof", type=Path, required=True)
    parser.add_argument("--older", type=Path)
    parser.add_argument("--older-cache", type=Path)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.older_cache and not args.older:
        parser.error("--older-cache also requires --older")
    result = {
        "history": replay(args.chains, args.proof, "chains"),
        "proof": replay(args.proof, args.proof, "proof"),
    }
    if args.replay:
        result["replay"] = replay(args.replay, args.replay, "replay")
    if args.older:
        result["older"] = replay_older(args.older, args.older_cache or args.older / "paired-flash-v3")
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            json.dump(result, out, indent=2, ensure_ascii=False)
    for key, summary in result.items():
        print(key, json.dumps({k: v for k, v in summary.items() if k != "cases"}))
    expected = {"history": 5, "proof": 37, "replay": 36, "older": 89}
    history = result["history"]
    if history["published_with_empty_votes"]:
        raise SystemExit("Historical findings published without confirmation.")
    if (any(history[k] != expected["history"] for k in
            ("focus_delivered", "path_evidence", "challenge_proposed", "challenge_sourced")) or
            any(row["references"] != expected[k] or row["all_source_once"] != expected[k]
                for k, row in result.items())):
        raise SystemExit("Incomplete routing. No inference or semantic scoring performed.")


if __name__ == "__main__":
    main()
