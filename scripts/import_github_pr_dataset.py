"""Import labelled public GitHub PR diffs into the Evaluation Harness JSONL format.

The manifest must contain repository, pull_request, split, pinned base and head
SHAs, a label_reference and expected_findings. Public PR content alone is not ground truth, so unlabelled
records are intentionally rejected.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from diffledger.evaluation.benchmark import validate_real_dataset
from diffledger.evaluation.manifest import validate_pinned_cases
from diffledger.evaluation.scoring import validate_case
from evoagent.diff_parser import parse_unified_diff
from evoagent.github import GitHubClient
from evoagent.review.incremental import comparison_covers_diff, normalize_sha


def build_record(item, client):
    repository = item["repository"]
    number = item["pull_request"]
    base, head = item.get("base_sha"), item.get("head_sha")
    record = {
        "schema_version": 1,
        "id": item.get("id", f"{repository}#{number}"),
        "repository": repository,
        "pull_request": number,
        "split": item["split"],
        "source": {
            "kind": "public-github-pr",
            "public_url": f"https://github.com/{repository}/pull/{number}",
            "base_sha": base, "head_sha": head, "label_reference": item.get("label_reference"),
        },
        "after_files": item.get("after_files", {}),
        "expected_findings": item["expected_findings"],
        "repair_validation": item.get("repair_validation", {}),
    }
    validate_pinned_cases([record])
    pull = client.get_pull_request(repository, number)
    base_ref = pull.get("base") or {}
    base_repository = base_ref.get("repo") or {}
    if base_repository.get("private") is not False:
        raise ValueError(f"PR {record['id']} requires a public repository")
    observed_head = normalize_sha((pull.get("head") or {}).get("sha"))
    if observed_head != head:
        raise ValueError(f"PR {record['id']} does not match the labelled head")

    comparison = client.compare_commits(repository, base, head)
    if (
        comparison.get("status") != "ahead"
        or (comparison.get("merge_base_commit") or {}).get("sha") != base
    ):
        raise ValueError(f"PR {record['id']} does not have the labelled base as its merge base")
    diff = client.fetch_compare_diff(repository, base, head)
    if not comparison_covers_diff(diff, comparison):
        raise ValueError(f"PR {record['id']} returned an incomplete comparison diff")
    record["diff"] = diff
    validate_case(record)
    if not parse_unified_diff(diff).added_lines:
        raise ValueError(f"PR {record['id']} has no added lines")
    return record

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", help="Labelled JSONL manifest")
    parser.add_argument("output", help="Evaluation JSONL output")
    parser.add_argument("--limit", type=int, default=300)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    client = GitHubClient(os.environ.get("GITHUB_TOKEN", ""), timeout=60)
    records = []
    with open(args.manifest, "r", encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            item = json.loads(raw)
            if not isinstance(item.get("expected_findings"), list):
                parser.error(f"manifest line {line_number} requires human-reviewed expected_findings")
            records.append(build_record(item, client))
            if len(records) >= args.limit:
                break
    if len(records) < args.limit:
        parser.error(f"manifest produced {len(records)} records; {args.limit} required")
    validate_pinned_cases(records)
    readiness = validate_real_dataset(records, args.limit)
    if not readiness["ready"]:
        parser.error(f"dataset failed production readiness gates: {readiness['gates']}")
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w", encoding="utf-8", newline="\n") as handle:
        handle.writelines(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records)
    print(f"wrote {len(records)} labelled public PRs to {args.output}")


if __name__ == "__main__":
    main()
