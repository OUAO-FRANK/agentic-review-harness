"""Prepare <id>.blind, then score <id>.grades with --score, for every PR including empty outputs.

Copy packet_sha256 from the blind file. Example:
{"packet_sha256": "...", "grades": {"C0": {"judgment": "hit", "reference": 0, "reason": "..."}}}
"""

import argparse
import hashlib
import json
from pathlib import Path
import random

from evoagent.diff_parser import parse_unified_diff
from scripts.benchmark_public_reviews import build_case
from scripts.compare_pro_flash import FLASH_MODEL
from scripts.flash_triplet import ARMS, FORMAT, digest, identity, input_case, valid_result, validate_pin


RUBRIC = {
    "hit": "Same failure mechanism and consequence as one listed reference. Supply its numeric index.",
    "F": "False, withdrawn or only a partial guess. Also use for any location outside added lines.",
    "T": "Concrete in-scope defect missing from the references.",
    "D": "Duplicate. Repeated hits within a system are automatically counted once.",
    "X": "Outside introduced correctness, reliability or performance issues.",
    "U": "Unresolved. Blocks promotion.",
}


def unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Repeated JSON key")
    return data


def packet(case, labels, raw):
    """Give comments neutral IDs. Do not send this packet to the reviewer under test."""
    references = {idx: dict(message=labels[idx]["message"], path=item["path"], start=item["start_line"],
                            end=item["end_line"])
                  for idx, item in zip(case["source"]["label_indices"], case["expected_findings"], strict=True)}
    order = [(name, i) for name in ARMS for i in range(len(raw[name]))]
    random.Random(digest(raw)).shuffle(order)
    mapping = {f"C{i}": item for i, item in enumerate(order)}
    added = {(item.path, item.line) for item in parse_unified_diff(case.get("diff", "")).added_lines}
    comments = {}
    for key, (name, index) in mapping.items():
        entry = raw[name][index]
        if not isinstance(entry, dict):
            entry = {"content": str(entry)}
        body = entry.get("content") or f"{entry.get('title', '')}\n{entry.get('explanation', '')}"
        path, line = entry.get("path"), entry.get("line", entry.get("start_line"))
        valid = isinstance(path, str) and type(line) is int and (path, line) in added
        comments[key] = {"path": path, "line": line, "text": body, "added_line": valid}
    return {"id": case["id"], "references": references, "comments": comments, "rubric": RUBRIC}, mapping


def read_run(root, pin, arm, config):
    data = (root / f"{pin['id']}.{arm}").read_bytes()
    row = json.loads(data)
    binding = identity(pin, arm, config)
    if (any(row.get(k) != v for k, v in binding.items()) or row["complete"] is not True
            or not valid_result(arm, row)):
        raise ValueError("Incomplete or mixed run")
    attempts = []
    for i, expected in enumerate(row["previous_attempts"], 1):
        attempt = (root / f"{pin['id']}.{arm}.attempt-{i}").read_bytes()
        prior = json.loads(attempt)
        if (hashlib.sha256(attempt).hexdigest() != expected or prior["complete"] is not False
                or prior["previous_attempts"] != row["previous_attempts"][:i - 1]
                or any(prior.get(k) != v for k, v in binding.items())):
            raise ValueError("Different retry history")
        attempts.append(prior)
    attempts.append(row)
    comments = row["data"]["comments"] if arm == "ocr3" else row["findings"]
    totals = {"input_tokens": 0, "output_tokens": 0}
    unknown = 0
    for attempt in attempts:
        calls = ([attempt.get("data", {}).get("summary") or {}] if arm == "ocr3" else attempt.get("usage", []))
        missing = not calls
        for call in calls:
            if call.get("model", FLASH_MODEL) != FLASH_MODEL:
                raise ValueError("Mixed model in retry history")
            for key in totals:
                if type(call.get(key)) is int and call[key] > 0 and not call.get("estimated"):
                    totals[key] += call[key]
                else:
                    missing = True
        unknown += missing
    run = dict(status="complete", model=FLASH_MODEL, reviewed_sha256=row["reviewed_sha256"],
               ms=sum(a["ms"] for a in attempts), attempts_missing_usage=unknown, **totals,
               raw_count=len(comments), comments=[], result_sha256=hashlib.sha256(data).hexdigest(),
               attempts=len(attempts))
    if arm == "repository":
        collaboration = row["summary"]["collaboration"]
        runtime = row["summary"]["execution"]["runtime"]
        budgets = {k: v for k, v in config["budgets"].items() if k != "max_diff_bytes"}
        if (runtime["reviewer"] != "contract-reviewer" or runtime["context_mode"] != "checkout"
                or runtime["model"] != FLASH_MODEL or runtime["provider"] != config["provider"]
                or runtime["budgets"] != budgets):
            raise ValueError("Repository execution differs from frozen settings")
        candidates = collaboration["candidate_findings"] + len(row["trace"].get("verified_limits", []))
        run.update(manual_review=collaboration["manual_review"], candidates=candidates,
                   quality=collaboration["quality"], runtime=runtime, coverage=collaboration.get("coverage"))
    return run, comments


def combine(pin, records, labels, case, grades=None):
    data, mapping = packet(case, labels["findings"], {k: r[1] for k, r in records.items()})
    # Bind anonymous IDs to the raw arm, candidate order, input snapshot and reference set.
    data["packet_sha256"] = digest([pin, records, data, mapping])
    if grades is None:
        return data
    if set(grades) != {"packet_sha256", "grades"} or grades["packet_sha256"] != data["packet_sha256"]:
        raise ValueError("Grades belong to a different packet")
    grades = grades["grades"]
    if not isinstance(grades, dict) or set(grades) != set(mapping):
        raise ValueError("Grade each comment exactly once")
    runs = {arm: dict(record[0], comments=[]) for arm, record in records.items()}
    seen = set()
    for key, (arm, i) in sorted(mapping.items(), key=lambda pair: pair[1]):
        comment = data["comments"][key]
        grade = grades[key]
        judgment = grade["judgment"]
        fields = {"judgment", "reason", "reference"} if judgment == "hit" else {"judgment", "reason"}
        if (set(grade) != fields or judgment not in RUBRIC
                or not isinstance(grade["reason"], str) or not grade["reason"].strip()):
            raise ValueError(f"{key}: invalid judgment or rationale")
        if not comment["added_line"] and judgment != "F":
            raise ValueError(f"{key}: invalid location, use F")
        item = dict(candidate=i, judgment=grade["judgment"], reason=grade["reason"], path=comment["path"],
                    line=comment["line"], blind_id=key, added_line=comment["added_line"],
                    comment_sha256=digest(records[arm][1][i]))
        if grade["judgment"] == "hit":
            if type(grade.get("reference")) is not int or grade["reference"] not in data["references"]:
                raise ValueError(f"{key}: unknown reference")
            ref = data["references"][grade["reference"]]
            location = comment["path"] == ref["path"] and ref["start"] <= comment["line"] <= ref["end"]
            signature = (arm, grade["reference"])
            if signature in seen:
                item.update(judgment="D", reason="Repeated reference within this arm. " + item["reason"])
            else:
                item.update(reference=grade["reference"], in_range=location)
                seen.add(signature)
        runs[arm]["comments"].append(item)
    return dict(**pin, url=f"https://github.com/{case['repository']}/pull/{pin['pr_number']}",
                references=list(data["references"]),
                packet_sha256=data["packet_sha256"], **runs)


def reconstruct(root, pins, revision, *, prepare=False):
    """Rebuild the complete score input from immutable originals, never from reported totals."""
    profile = json.loads((root / "run-profile.json").read_bytes())
    config = profile["config"]
    if (not pins or profile["pins_sha256"] != digest(pins) or config["format"] != FORMAT
            or config["model"] != FLASH_MODEL or len({p["id"] for p in pins}) != len(pins)):
        raise ValueError("Frozen sample or model mismatch")
    for pin in pins:
        validate_pin(pin)
        if pin["revision"] != revision:
            raise ValueError("Label revision mismatch")
    # Do not read any reference label until all model outputs are complete.
    collected = [{arm: read_run(root, pin, arm, config) for arm in ARMS} for pin in pins]
    if len({digest(result["repository"][0]["runtime"]) for result in collected}) != 1:
        raise ValueError("Repository reviewer changed within the sample")
    report = {"format": FORMAT, "revision": revision, "profile": profile, "per_case": []}
    for pin, records in zip(pins, collected, strict=True):
        name = pin["id"]
        raw = (root / (name + ".gold")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != pin["labels_sha256"]:
            raise ValueError(f"{name}: different reference labels")
        labels = json.loads(raw)
        code = input_case(pin, root / "repos" / name)
        case = build_case(labels, code["diff"], revision, split="holdout")
        if (case["id"] != name or case["repository"].lower() != code["repository"].lower()
                or case["pull_request"] != code["pull_request"]
                or any(case["source"][k + "_sha"] != pin[k] for k in ("base", "head"))):
            raise ValueError("Reference snapshot mismatch")
        packet_file = root / (name + ".blind")
        expected = combine(pin, records, labels, case)
        if prepare and not packet_file.exists():
            with packet_file.open("x", encoding="utf8") as out:
                json.dump(expected, out, indent=2, ensure_ascii=False)
        elif digest(json.loads(packet_file.read_bytes(), object_pairs_hook=unique_keys)) != digest(
                json.loads(json.dumps(expected))):
            raise ValueError(f"{name}: blind packet mismatch")
        if not prepare:
            raw_grades = (root / (name + ".grades")).read_bytes()
            grades = json.loads(raw_grades, object_pairs_hook=unique_keys)
            result = combine(pin, records, labels, case, grades)
            result["grades_sha256"] = hashlib.sha256(raw_grades).hexdigest()
            report["per_case"].append(result)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--score", action="store_true", help="Read <id>.grades and produce scored.json")
    args = parser.parse_args()
    root = args.root
    pins = json.loads((root / "pinned.json").read_bytes())
    report = reconstruct(root, pins, args.revision, prepare=not args.score)
    if args.score:
        from scripts.paired_gate import evaluate
        report["gate"] = evaluate(pins, report, root=root)
        with (root / "scored.json").open("x", encoding="utf8") as out:
            json.dump(report, out, indent=2, ensure_ascii=False)
        print(json.dumps(report["gate"], indent=2))
        return int(not report["gate"]["passed"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
