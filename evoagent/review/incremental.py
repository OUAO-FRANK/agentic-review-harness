"""Select a pinned GitHub PR diff and its review scope."""

import json
import re
import uuid
from urllib.error import HTTPError

from ..diff_parser import iter_diff_lines


_SHA = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)


def normalize_sha(sha):
    return sha.lower() if isinstance(sha, str) and _SHA.fullmatch(sha) else None


def pull_revision(pull):
    refs = tuple(normalize_sha((pull.get(ref) or {}).get("sha")) for ref in ("base", "head"))
    return refs if all(refs) else None


def revision_task_id(tenant, repository, number, revision):
    key = json.dumps([tenant, repository.lower(), number, *revision], separators=(",", ":"))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "diffledger:github-review:" + key))


class StalePullRequest(ValueError):
    """The current PR no longer matches the webhook snapshot."""


def select_diff(client, repository, number, revision, anchor, max_bytes, *, before=None):
    def check_revision():
        if pull_revision(client.get_pull_request(repository, number)) != revision:
            raise StalePullRequest("PR base or head moved before its review diff was captured")

    check_revision()
    reason = "no-anchor"
    if anchor:
        try:
            comparison = client.compare_commits(repository, anchor, revision[1])
            is_advance = _is_ancestor(comparison, anchor)
            if is_advance and before and before not in {anchor, revision[1]}:
                is_advance = _is_ancestor(client.compare_commits(repository, before, revision[1]), before)
            if is_advance:
                delta = client.fetch_compare_diff(repository, anchor, revision[1])
                if len(delta.encode("utf-8")) <= max_bytes and comparison_covers_diff(delta, comparison):
                    check_revision()
                    return delta, _scope(revision, "incremental", anchor, "ancestor")
                reason = "unusable-delta"
            else:
                reason = "non-ancestor"
        except (ValueError, RuntimeError, HTTPError) as exc:
            if isinstance(exc, StalePullRequest):
                raise
            remote = exc if isinstance(exc, HTTPError) else exc.__cause__
            if isinstance(remote, HTTPError) and remote.code in (401, 403, 429):
                raise
            reason = "comparison-unavailable"
    url = "https://api.github.com/repos/%s/pulls/%d" % (repository, number)
    diff = client.fetch_diff(url)
    check_revision()
    return diff, _scope(revision, "full", revision[0], reason)


def _is_ancestor(comparison, sha):
    return (
        comparison.get("status") == "ahead"
        and (comparison.get("merge_base_commit") or {}).get("sha") == sha
    )


def comparison_covers_diff(diff, comparison):
    files = comparison.get("files")
    # The compare endpoint caps the file list at 300.
    if not isinstance(files, list) or len(files) >= 300:
        return False
    if any(
        not isinstance(file, dict)
        or any(type(file.get(key)) is not int or file[key] < 0 for key in ("additions", "deletions"))
        for file in files
    ):
        return False
    added = removed = 0
    for kind, content in iter_diff_lines(diff, strict=True):
        if kind == "body":
            added += content.startswith("+")
            removed += content.startswith("-")
    return (
        added == sum(file["additions"] for file in files)
        and removed == sum(file["deletions"] for file in files)
        and (bool(diff.strip()) or not files)
    )


def _scope(revision, mode, anchor, reason):
    return {
        "mode": mode, "reason": reason, "base_sha": revision[0],
        "head_sha": revision[1], "anchor_sha": anchor,
    }
