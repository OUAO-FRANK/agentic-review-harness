"""Immutable inputs and identities for a review run."""

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from ..diff_parser import file_header_path, iter_diff_lines, parse_unified_diff

_SHA = re.compile(r"^[0-9a-fA-F]{40}$")


@dataclass(frozen=True)
class ChangedFile:
    path: str
    added_lines: tuple[int, ...]


@dataclass(frozen=True)
class ChangeSet:
    base_sha: str
    head_sha: str
    files: tuple[ChangedFile, ...]

    @classmethod
    def from_diff(cls, diff: str, base_sha: str, head_sha: str) -> "ChangeSet":
        if not _SHA.fullmatch(base_sha) or not _SHA.fullmatch(head_sha):
            raise ValueError("base_sha and head_sha must be 40-character hex SHAs")
        added: dict[str, list[int]] = {}
        old_path = ""
        for kind, line in iter_diff_lines(diff):
            if kind == "boundary":
                old_path = ""
            elif kind == "old-file":
                old_path = file_header_path(line)
            elif kind == "new-file":
                new_path = file_header_path(line)
                path = old_path if new_path == "/dev/null" else new_path
                if not path or path == "/dev/null" or path in added:
                    raise ValueError("diff contains an invalid or duplicate path")
                added[path] = []
        for line in parse_unified_diff(diff).added_lines:
            if line.path in added:
                added[line.path].append(line.line)
        return cls(base_sha.lower(), head_sha.lower(), tuple(
            ChangedFile(path, tuple(lines)) for path, lines in added.items()
        ))

    def file(self, path: str) -> ChangedFile:
        return next(item for item in self.files if item.path == path)


@dataclass(frozen=True)
class ReviewGroup:
    group_id: str
    head_sha: str
    paths: tuple[str, ...]
    reason: str
    token_budget: int = 0
    estimated_tokens: int = 0

    @classmethod
    def from_paths(
        cls, change: ChangeSet, paths: Iterable[str], reason: str,
        token_budget: int = 0, estimated_tokens: int = 0,
    ) -> "ReviewGroup":
        selected = tuple(paths)
        if not selected or len(selected) != len(set(selected)):
            raise ValueError("review group paths must be nonempty and unique")
        known = {item.path for item in change.files}
        if not set(selected) <= known:
            raise ValueError("review group contains a path outside the change set")
        if not reason:
            raise ValueError("review group reason is required")
        return cls._from_validated_paths(
            change.head_sha, selected, reason, token_budget, estimated_tokens,
        )

    @classmethod
    def _from_validated_paths(
        cls, head_sha: str, paths: Iterable[str], reason: str,
        token_budget: int, estimated_tokens: int,
    ) -> "ReviewGroup":
        ordered = tuple(sorted(paths))
        identity = hashlib.sha256(
            (head_sha + "\0" + "\0".join(ordered)).encode("utf-8")
        ).hexdigest()[:16]
        return cls(identity, head_sha, ordered, reason, token_budget, estimated_tokens)


@dataclass(frozen=True)
class ContextItem:
    path: str
    start_line: int
    end_line: int
    content: str
    reason: str
    tool: str
    estimated_tokens: int
    content_hash: str


@dataclass(frozen=True)
class ContextBundle:
    group_id: str
    head_sha: str
    token_budget: int
    total_tokens: int
    items: tuple[ContextItem, ...]
