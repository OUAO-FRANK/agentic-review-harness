"""Read committed blobs without checking out, importing or executing repository code."""
import ast
from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO
from itertools import islice, zip_longest
from pathlib import PurePosixPath
import subprocess
import sys
from time import monotonic
from types import MappingProxyType

from ..diff_parser import HUNK_HEADER, file_header_path, iter_diff_lines
from .coverage import inventory
from .incremental import normalize_sha

_MAX_FILE = 256 * 1024
_MAX_TOTAL = 8 * 1024 * 1024
_MAX_FILES = 1000
_REMOTE_FILES = 32
_REMOTE_SECONDS = 30
_CONTEXT_PATHS = 8
_SOURCE = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".mts", ".cts", ".cjs", ".go", ".java", ".rb", ".rs",
           ".c", ".h", ".cpp", ".cs", ".php", ".kt", ".sql"}
_EMPTY = MappingProxyType({})


@dataclass(frozen=True)
class Snapshot:
    mode: str
    anchor_sha: str | None
    head_sha: str | None
    base: Mapping[str, str]
    head: Mapping[str, str]
    gaps: tuple[str, ...]

    def describe(self):
        return dict(mode=self.mode, anchor_sha=self.anchor_sha, head_sha=self.head_sha,
                    base_files=len(self.base), head_files=len(self.head), gaps=list(self.gaps))


def _git(policy, *args, data=None):
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", policy.checkout, *args],
        input=data, capture_output=True, timeout=15, check=True,
    )
    return result.stdout


def _tree(policy, sha):
    entries = {}
    for row in _git(policy, "ls-tree", "-r", "-l", "-z", sha).split(b"\0"):
        if row:
            metadata, path = row.split(b"\t", 1)
            mode, kind, oid, size = metadata.split()
            entries[path.decode("utf-8")] = (mode, oid, int(size) if kind == b"blob" else 0)
    return entries


def _sources(policy, tree, priority, gaps):
    chosen = {}
    size = 0
    for path in sorted(tree, key=lambda p: (p not in priority, p)):
        if path not in priority and PurePosixPath(path).suffix.lower() not in _SOURCE:
            continue
        if policy.decision(path)["scope"] != "review":
            continue
        mode, oid, length = tree[path]
        if mode not in (b"100644", b"100755"):
            if path in priority:
                gaps.add("non-regular-file")
            continue
        if len(chosen) >= _MAX_FILES or length > _MAX_FILE or size + length > _MAX_TOTAL:
            gaps.add("snapshot-limit")
            continue
        chosen[path] = oid
        size += length
    sources = {}
    if chosen:
        stream = BytesIO(_git(policy, "cat-file", "--batch",
                              data=b"".join(oid + b"\n" for oid in chosen.values())))
        for path, expected in chosen.items():
            oid, kind, length = stream.readline().split()
            if oid != expected or kind != b"blob":
                raise ValueError("unexpected Git object")
            content = stream.read(int(length))
            if stream.read(1) != b"\n":
                raise ValueError("truncated Git object")
            try:
                if b"\0" in content:
                    gaps.add("non-text-file")
                else:
                    sources[path] = content.decode("utf8")
            except UnicodeError:
                gaps.add("non-text-file")
    return sources


def _remote(policy, github, sha, paths, gaps, deadline, cancelled, *, prior=None):
    sources = {}
    # Optional reads only run after a complete first pass. Every previous attempt succeeded.
    attempts = len(prior or {})
    remaining = _MAX_TOTAL - sum(len(text.encode()) for text in (prior or {}).values())
    for path in paths:
        if policy.decision(path)["scope"] != "review":
            continue
        if attempts >= _REMOTE_FILES:
            gaps.add("remote-file-limit")
            break
        if monotonic() >= deadline:
            gaps.add("snapshot-timeout")
            break
        if cancelled and cancelled():
            gaps.add("snapshot-cancelled")
            break
        attempts += 1
        try:
            file = github.get_file(policy.repository, path, sha, deadline=deadline)
            contents = file["decoded_content"]
            if file.get("path") != path or file.get("type") != "file" or not isinstance(contents, str):
                raise ValueError("unexpected GitHub content")
            size = len(contents.encode())
            if file.get("size", size) != size:
                raise ValueError("truncated GitHub content")
            if size <= min(remaining, _MAX_FILE) and "\0" not in contents:
                sources[path] = contents
                remaining -= size
            else:
                gaps.add("snapshot-limit")
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            if prior is None:
                gaps.add("source-unavailable")
            elif not (isinstance(exc, FileNotFoundError) or getattr(exc.__cause__ or exc, "code", None) == 404):
                gaps.add("context-unavailable")
                break
    return sources


def _imports(path, text):
    """Literal module paths only. Never resolve imports through the local Python installation."""
    try:
        statements = ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError):
        return
    parent = PurePosixPath(path).parent
    for node in statements:
        if isinstance(node, ast.ImportFrom):
            if node.level > 1 or (node.level and not parent.parts):
                continue
            root = parent if node.level else PurePosixPath()
            names = [node.module] if node.module else [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            root = PurePosixPath()
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            if name == "*" or (not root.parts and name.split(".")[0] in sys.stdlib_module_names):
                continue
            module = root.joinpath(*name.split("."))
            yield str(module.with_suffix(".py"))


def _extend_context(policy, github, anchor, tip, files, base, head, gaps, deadline, cancelled):
    """Augment a validated pair of changed-file snapshots with a bounded Python neighborhood."""
    # Reserve a read for each side. Reading head first avoids paying for absent or unrelated callers.
    limit = min(_CONTEXT_PATHS, policy.rules.get("max_queries", 64) // 2)
    if not limit:
        return False
    changed = {f["path"] for f in files if f["kind"] in ("modify", "add")
               and f["path"].endswith(".py") and f["path"] in head and (f["added"] or f["removed"])}
    touched = {f["path"] for f in files} | {f["previous"] for f in files if "previous" in f}
    targets = set()
    candidates = []
    for path in sorted(changed):
        source = PurePosixPath(path)
        parent = source.parent
        test = f"test_{source.stem}.py"
        siblings = (p for p in _imports(path, head[path]) if PurePosixPath(p).parent == parent)
        imports = list(islice(siblings, limit))
        targets.update(imports)
        candidates.append((parent / "main.py", PurePosixPath("tests") / test, *imports[:1],
                           parent / "service.py", parent / test, parent / "caller.py", *imports[1:],
                           parent / "tests" / test, parent / f"{source.stem}_test.py"))
    # Interleave modules so one file cannot exhaust all probes before its peers get a turn.
    ordered = dict.fromkeys(str(p) for row in zip_longest(*candidates) for p in row if p)
    paths = [p for p in ordered if p not in touched and policy.decision(p)["scope"] == "review"]
    if not paths:
        return False
    extra = _remote(policy, github, tip, paths[:limit], gaps, deadline, cancelled, prior=head)
    # Resolve one wrapper hop among existing probes. Never fetch imports of a candidate.
    available = changed | extra.keys()
    edges = {p: available.intersection(_imports(p, text)) for p, text in extra.items()}
    direct = {p for p, imports in edges.items() if imports & changed}
    linked = {p: text for p, text in extra.items() if p in targets or p in direct or edges[p] & direct}
    if not linked:
        return False
    head.update(linked)
    if not gaps.intersection({"snapshot-cancelled", "snapshot-timeout", "context-unavailable"}):
        base.update(_remote(policy, github, anchor, linked, gaps, deadline, cancelled, prior=base))
    return True


def _lines(text):
    return text.replace("\r\n", "\n").removesuffix("\n").split("\n") if text else []


def _matches(diff, base, head):
    """Check hunk coordinates, context and unchanged spans against both versions."""
    old = new = []
    i = j = 0
    active = False
    seen = set()
    for kind, line in iter_diff_lines(diff, strict=True):
        if kind == "old-file":
            if active and old[i:] != new[j:]:
                return False
            old_path = file_header_path(line)
            active = False
        elif kind == "new-file":
            path = file_header_path(line)
            key = old_path if path == "/dev/null" else path
            if key in seen:
                return False
            seen.add(key)
            active = ((old_path == "/dev/null" or old_path in base)
                      and (path == "/dev/null" or path in head))
            if active:
                old, new = _lines(base.get(old_path, "")), _lines(head.get(path, ""))
                i = j = 0
        elif active and kind == "hunk":
            header = HUNK_HEADER.match(line)
            a = int(header["old"]) - int(header["old_count"] != "0")
            b = int(header["new"]) - int(header["new_count"] != "0")
            if not (i <= a <= len(old) and j <= b <= len(new)) or old[i:a] != new[j:b]:
                return False
            i, j = a, b
        elif active and kind == "body":
            if line.startswith((" ", "-")):
                if i >= len(old) or old[i] != line[1:]:
                    return False
                i += 1
            if line.startswith((" ", "+")):
                if j >= len(new) or new[j] != line[1:]:
                    return False
                j += 1
    return not active or old[i:] == new[j:]


def capture(policy, diff, base_sha, head_sha, *, github=None, merge_base=False, cancelled=None):
    anchor, tip = normalize_sha(base_sha), normalize_sha(head_sha)
    mode = "git" if policy.checkout else "github" if github else "diff"

    def empty(reason):
        return Snapshot(mode, anchor, tip, _EMPTY, _EMPTY, (reason,))

    if mode == "diff":
        return empty("diff-only")
    if not (anchor and tip):
        return empty("missing-revision")
    gaps = set()
    files = inventory(diff)
    left = {f.get("previous", f["path"]) for f in files if f["kind"] != "add"}
    right = {f["path"] for f in files if f["kind"] != "delete"}
    try:
        if mode == "git":
            if merge_base:
                anchor = normalize_sha(_git(policy, "merge-base", anchor, tip).decode().strip())
                if not anchor:
                    return empty("source-unavailable")
            before, after = _tree(policy, anchor), _tree(policy, tip)
            changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
            if changed - (left | right):
                gaps.add("incomplete-diff")
            if (left | right) - changed or not left <= before.keys() or not right <= after.keys():
                return empty("source-mismatch")
            base = _sources(policy, before, left, gaps)
            head = _sources(policy, after, right, gaps)
        else:
            for entry in files:
                if "previous" in entry:
                    pair = (entry["previous"], entry["path"])
                    if any(policy.decision(path)["scope"] != "review" for path in pair):
                        left.difference_update(pair)
                        right.difference_update(pair)
            deadline = monotonic() + _REMOTE_SECONDS
            if merge_base:
                if cancelled and cancelled():
                    return empty("snapshot-cancelled")
                response = github.compare_commits(policy.repository, anchor, tip, deadline=deadline)
                anchor = normalize_sha((response.get("merge_base_commit") or {}).get("sha"))
                if not anchor:
                    return empty("source-unavailable")
            base = _remote(policy, github, anchor, sorted(left), gaps, deadline, cancelled)
            head = _remote(policy, github, tip, sorted(right), gaps, deadline, cancelled)
    except (subprocess.SubprocessError, OSError, ValueError, RuntimeError, TypeError, KeyError):
        return empty("source-unavailable")
    try:
        if not _matches(diff, base, head):
            return empty("source-mismatch")
    except ValueError:
        return empty("malformed-diff")
    if mode == "github":
        expanded = not gaps and _extend_context(policy, github, anchor, tip, files, base, head,
                                                gaps, deadline, cancelled)
        gaps.add("bounded-source-search" if expanded else "changed-files-only")
    return Snapshot(mode, anchor, tip, MappingProxyType(base), MappingProxyType(head), tuple(sorted(gaps)))
