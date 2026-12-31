"""Select a pinned GitHub PR diff and its review scope."""

import json
import re
import uuid
from urllib.error import HTTPError

from ..diff_parser import file_header_path, iter_diff_lines

_SHA = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)


def normalize_sha(sha):
    return sha.lower() if isinstance(sha, str) and _SHA.fullmatch(sha) else None


def pull_revision(pull):
    refs = tuple(normalize_sha((pull.get(ref) or {}).get("sha")) for ref in ("base", "head"))
    return refs if all(refs) else None


def eligible_pull(pull, repository, number, head=None):
    """Require a pinned, open PR by a trusted person in the same repository."""
    revision = pull_revision(pull)
    return (
        revision is not None and (head is None or revision[1] == head)
        and pull.get("number") == number and pull.get("state") == "open"
        and pull.get("draft") is False and pull["base"].get("ref") == "main"
        and all(str((pull[ref].get("repo") or {}).get("full_name", "")).lower() == repository.lower()
                for ref in ("head", "base"))
        and (pull.get("user") or {}).get("type") == "User"
        and pull.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}
    )


def matches_webhook(pull, repository, number, revision):
    return pull_revision(pull) == tuple(revision) and eligible_pull(pull, repository, number)


def revision_task_id(tenant, repository, number, revision):
    key = json.dumps([tenant, repository.lower(), number, *revision], separators=(",", ":"))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "diffledger:github-review:" + key))


class StalePullRequest(ValueError):
    """The current PR no longer matches the webhook snapshot."""


def select_diff(client, repository, number, revision, anchor, max_bytes, *, before=None):
    def check_revision():
        pull = client.get_pull_request(repository, number)
        if pull_revision(pull) != revision:
            raise StalePullRequest("PR base or head moved before its review diff was captured")
        if not eligible_pull(pull, repository, number):
            raise StalePullRequest("PR is no longer eligible for review")
        return pull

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
    pull = check_revision()
    scope = _scope(revision, "full", revision[0], reason)
    # PR totals describe the full range, never a comparison between two heads.
    totals = {key: pull[key] for key in ("changed_files", "additions", "deletions")
              if type(pull.get(key)) is int and pull[key] >= 0}
    if totals:
        scope["pr_totals"] = totals
    return diff, scope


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

    expected = {}
    rename_sources = {}
    metadata_paths = {}
    for file in files:
        if not isinstance(file, dict):
            return False
        path = file.get("filename")
        counts = [file.get("additions"), file.get("deletions")]
        if not isinstance(path, str) or not path or path in expected:
            return False
        if any(type(count) is not int or count < 0 for count in counts):
            return False
        expected[path] = counts
        previous = file.get("previous_filename", path)
        if not isinstance(previous, str) or not previous:
            return False
        if previous != path:
            rename_sources[path] = previous
        if counts == [0, 0]:
            header = f"diff --git a/{previous} b/{path}"
            # An unquoted path can contain the same text as the separator.
            if header.count(" b/") == 1:
                metadata_paths[header] = path

    observed = {}
    metadata_sections = []
    boundary = current = None
    old_path = ""
    for kind, content in iter_diff_lines(diff, strict=True):
        if kind == "boundary":
            if boundary is not None:
                metadata_sections.append(boundary)
            boundary, current = content, None
        elif kind == "old-file":
            old_path = file_header_path(content)
        elif kind == "new-file":
            new_path = file_header_path(content)
            path = old_path if new_path == "/dev/null" else new_path
            counts = expected.get(path)
            if counts is None or path in observed:
                return False
            previous = rename_sources.get(path)
            if old_path == "/dev/null":
                if previous or counts[1]:
                    return False
            elif old_path != (previous or path):
                return False
            if new_path == "/dev/null" and (previous or counts[0]):
                return False
            current = observed[path] = [0, 0]
            boundary = None
        elif kind == "body" and current is not None:
            current[0] += content.startswith("+")
            current[1] += content.startswith("-")

    if boundary is not None:
        metadata_sections.append(boundary)
    for header in metadata_sections:
        path = metadata_paths.get(header)
        if path is None or path in observed:
            return False
        observed[path] = [0, 0]
    return observed == expected and (bool(observed) or not diff.strip())


def _scope(revision, mode, anchor, reason):
    return {
        "mode": mode, "reason": reason, "base_sha": revision[0],
        "head_sha": revision[1], "anchor_sha": anchor,
    }
