"""Build auditable source context for a review group."""

import ast
import hashlib
import re
import subprocess
from bisect import bisect_left
from collections.abc import Iterable
from heapq import heappop, heappush
from io import StringIO
from itertools import chain, zip_longest
from pathlib import Path

from ..context_manager import SYMBOL, estimate_tokens
from ..repository_tools import read_repository_source
from .tree_sitter_context import tree_sitter_spans
from .planner import ChangePlanner
from .types import ChangeSet, ContextBundle, ContextItem, ReviewGroup


def _enclosing_spans(
    symbols: Iterable[tuple[int, int]], lines: Iterable[int],
) -> dict[int, tuple[int, int]]:
    """Find the shortest covering symbol for each line, preferring earlier starts on ties."""
    pending = iter(sorted(symbols))
    next_span = next(pending, None)
    active: list[tuple[int, int, int]] = []
    enclosing = {}
    for line in sorted(set(lines)):
        while next_span is not None and next_span[0] <= line:
            start, end = next_span
            if line <= end:
                heappush(active, (end - start, start, end))
            next_span = next(pending, None)
        while active and active[0][2] < line:
            heappop(active)
        if active:
            _, start, end = active[0]
            enclosing[line] = (start, end)
    return enclosing


def _changed_symbol_spans(
    enclosing: dict[int, tuple[int, int]], changed_lines: list[int],
) -> dict[tuple[int, int], list[int]]:
    changed_spans: dict[tuple[int, int], list[int]] = {}
    for line in changed_lines:
        span = enclosing.get(line)
        if span is not None:
            changed_spans.setdefault(span, []).append(line)
    return changed_spans


def _python_spans(
    source: str, path: str, lines: list[str], changed_lines: list[int],
) -> tuple[dict[tuple[int, int], list[int]], list[tuple[int, int, str]]]:
    """Extract changed symbols and their imports from sorted changed lines."""
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, RecursionError):
        return {}, []

    symbols = []
    import_nodes = []
    loads = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = node.lineno
            if node.decorator_list:
                start = node.decorator_list[0].lineno
                # A parenthesized decorator can start before its AST expression.
                while not lines[start - 1].lstrip().startswith("@"):
                    start -= 1
            symbols.append((start, node.end_lineno or node.lineno))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            import_nodes.append(node)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loads.append(node)

    changed = set(changed_lines)
    enclosing = _enclosing_spans(symbols, changed.union(node.lineno for node in import_nodes))
    changed_spans = _changed_symbol_spans(enclosing, changed_lines)
    covered = _enclosing_spans(changed_spans, {node.lineno for node in loads} - changed)
    names = {
        node.id for node in loads if node.lineno in changed or node.lineno in covered
    }

    imports = []
    for node in import_nodes:
        referenced = any((alias.asname or alias.name.split(".")[0]) in names for alias in node.names)
        scope = enclosing.get(node.lineno)
        if scope is not None:
            index = bisect_left(changed_lines, scope[0])
            if not referenced or index == len(changed_lines) or changed_lines[index] > scope[1]:
                continue
        reason = "direct-import" if referenced else "module-import"
        imports.append((node.lineno, node.end_lineno or node.lineno, reason))
    return changed_spans, imports


class ContextBuilder:
    """Read source snippets from the supplied checkout of the change's head."""

    def __init__(self, repository_root: str | Path, change: ChangeSet):
        self.root = Path(repository_root).resolve()
        self.change = change
        self._files = {file.path: file for file in change.files}

    def build(self, group: ReviewGroup, token_budget: int | None = None) -> ContextBundle:
        """Apply the group limit and any tighter override to estimated source tokens."""
        files = self._files
        if group.head_sha != self.change.head_sha or not set(group.paths) <= files.keys():
            raise ValueError("review group must belong to the change set")
        if type(group.token_budget) is not int or group.token_budget < 0:
            raise ValueError("group token budget must be a nonnegative integer")
        budget = group.token_budget if token_budget is None else token_budget
        if type(budget) is not int or budget < 0:
            raise ValueError("token_budget must be a nonnegative integer")
        if group.token_budget:
            budget = min(budget, group.token_budget)

        items: list[ContextItem] = []
        seen: set[str] = set()
        covered: dict[tuple[str, int], int] = {}
        total = 0
        minimum = estimate_tokens("x")

        def keep(path: str, start: int, end: int, content: str, reason: str, tool: str = "source-line") -> bool:
            nonlocal total
            if end <= covered.get((path, start), 0) or content in seen:
                return True
            tokens = estimate_tokens(content)
            if total + tokens > budget:
                return False
            items.append(ContextItem(
                path, start, end, content, reason, tool, tokens,
                hashlib.sha256(content.encode("utf-8")).hexdigest(),
            ))
            seen.add(content)
            total += tokens
            # Only a single accepted span may cover a candidate. Adjacent spans do not combine.
            if start < end:
                for line in range(start, end + 1):
                    covered[path, line] = max(end, covered.get((path, line), 0))
            return True

        fallback_lines: list[tuple[str, int, str]] = []
        direct_imports = []
        other_imports = []
        for path in sorted(group.paths):
            if budget - total < minimum:
                break
            added = files[path].added_lines
            if not added:
                continue
            try:
                source = read_repository_source(self.root, path)
            except (OSError, ValueError, RuntimeError, SyntaxError):
                continue
            if "\x00" in source:
                continue
            lines = list(StringIO(source))
            changed_lines = sorted({line for line in added if 1 <= line <= len(lines)})
            if not changed_lines:
                continue
            suffix = Path(path).suffix.lower()
            if suffix == ".py":
                changed_spans, dependency_spans = _python_spans(source, path, lines, changed_lines)
                tool = "python-ast"
            else:
                symbols, module_imports = tree_sitter_spans(source, suffix)
                enclosing = _enclosing_spans(symbols, changed_lines)
                changed_spans = _changed_symbol_spans(enclosing, changed_lines)
                dependency_spans = [(start, end, "module-import") for start, end in module_imports]
                tool = "tree-sitter"
            for (start, end), anchors in sorted(changed_spans.items()):
                if budget - total < minimum:
                    break
                if end <= covered.get((path, start), 0):
                    continue
                content = "".join(lines[start - 1:end])
                if not keep(path, start, end, content, "changed-symbol", tool):
                    fallback_lines.extend((path, line, lines[line - 1]) for line in anchors)
            if budget - total < minimum:
                break
            enclosed = {line for anchors in changed_spans.values() for line in anchors}
            fallback_lines.extend(
                (path, line, lines[line - 1]) for line in changed_lines if line not in enclosed
            )
            for start, end, reason in sorted(dependency_spans):
                queue = direct_imports if reason == "direct-import" else other_imports
                queue.append((path, start, end, "".join(lines[start - 1:end]), reason, tool))

        for path, line, content in fallback_lines:
            if budget - total < minimum:
                break
            keep(path, line, line, content, "changed-line")
        for item in chain(direct_imports, other_imports):
            if budget - total < minimum:
                break
            keep(*item)
        return ContextBundle(group.group_id, group.head_sha, budget, total, tuple(items))

_SOURCE = {"py", "go", "ts", "tsx", "mts", "cts", "js", "jsx", "mjs", "cjs", "java", "cs", "php",
           "kt", "kts", "swift", "rs", "c", "cpp", "h", "rb", "vue", "svelte", "sql", "scala",
           "json", "yaml", "yml", "toml", "css", "scss", "html", "razor"}
_CALL = re.compile(r"\b([A-Za-z_]\w{3,})\s*\(")
_COMMON = {"return", "function", "require", "import", "print", "range", "error", "catch",
           "switch", "super", "test", "assert", "expect", "String", "StringBuilder"}


def is_source_path(path: str) -> bool:
    """Apply one source policy to both snapshot indexing and reference lookup."""
    if not ChangePlanner.is_reviewable(path):
        return False
    file = Path(path)
    suffix = file.suffix[1:].lower()
    if file.name != "Dockerfile" and suffix not in _SOURCE | {"sh", "bash", "ps1"}:
        return False
    if file.stem.lower() in {"credentials", "secrets", "tokens"}:
        return False
    parts = file.parts
    if suffix in {"yml", "yaml"} and parts[:2] == (".github", "workflows") and len(parts) == 3:
        parts = parts[2:]
    return not any(part.startswith(".") for part in parts)


def _references(root, change, names):
    """Find tracked callers, definitions and tests without loading the whole checkout."""
    if not names:
        return
    entries = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "--stage", "-z"], timeout=20,
    )
    changed = {item.path for item in change.files}
    pattern = re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, names)) + r")(?![\w-])")
    scanned = 0
    for entry in entries.split(b"\0"):
        meta, _, raw_path = entry.partition(b"\t")
        if not meta.startswith(b"100"):
            continue
        path = raw_path.decode("utf8", errors="replace")
        if path in changed or not is_source_path(path):
            continue
        try:
            size = (root / path).stat().st_size
            if size > 300_000:
                continue
            scanned += size
            if scanned > 32_000_000:
                break
            lines = read_repository_source(root, path).splitlines()
        except (OSError, ValueError, RuntimeError, SyntaxError):
            continue
        for number, text in enumerate(lines, 1):
            if len(text) <= 480 and pattern.search(text):
                start = max(1, number - 2)
                yield path, start, "\n".join(lines[start - 1:number + 3])
                break


def review_context(root, change, parsed, budget=3600, *, removed=()):
    """Share real source excerpts across draft and verification calls. No labels are used."""
    root = Path(root).resolve(strict=True)
    if change.head_sha != "0" * 40:
        def git(*args):
            return subprocess.check_output(["git", "-C", str(root), *args], timeout=20).strip()
        if git("rev-parse", "HEAD").decode() != change.head_sha or git("status", "--porcelain", "-uno"):
            raise ValueError("Expected a clean checkout at the review head")
    builder = ContextBuilder(root, change)
    names = {}
    evidence = []
    spent = 0
    # Existing consumers still call the old API after a rename.
    for text in removed:
        for name in SYMBOL.findall(text) + re.findall(r"--[a-zA-Z][\w-]+(?=\s*:)", text):
            names.setdefault(name, None)
    for item in parsed.added_lines:
        for name in SYMBOL.findall(item.content):
            names.setdefault(name, None)
    for item in parsed.added_lines:
        for name in _CALL.findall(item.content):
            if name not in _COMMON and len(name) >= 4:
                names.setdefault(name, None)
    for group in ChangePlanner().plan(change):
        if spent >= budget // 2:
            break
        bundle = builder.build(group, min(650, budget // 2 - spent))
        for part in bundle.items:
            if part.reason == "changed-line" or len(part.content.splitlines()) < 2:
                continue
            evidence.append({"path": part.path, "line": part.start_line, "reason": part.reason,
                             "text": part.content})
            spent += part.estimated_tokens
            for name in SYMBOL.findall(part.content):
                names.setdefault(name, None)

    tests, callers = [], []
    for path, start, text in _references(root, change, list(names)[:64]):
        is_test = any(token in path.lower() for token in ("test", "spec.", "fixture"))
        (tests if is_test else callers).append({
            "path": path, "line": start, "reason": "related-test" if is_test else "symbol-use", "text": text,
        })
        if len(tests) >= 24 and len(callers) >= 24:
            break
    # Reserve space for both tests and callers before spending the remaining budget.
    for pair in zip_longest(callers, tests):
        for snippet in pair:
            if snippet is None:
                continue
            cost = estimate_tokens(snippet)
            if spent + cost > budget:
                continue
            evidence.append(snippet)
            spent += cost
            if len(evidence) >= 24 or budget - spent < 25:
                return evidence
    return evidence


def challenge_context(root, change, drafts):
    """Read the head around actual proposals, then look for unchanged callers or guard definitions."""
    root = Path(root)
    symbols = {}
    excerpts = []
    used = set()
    for draft in drafts:
        path, line = draft["path"], draft["line"]
        if (path, line) in used or not ChangePlanner.is_reviewable(path):
            continue
        used.add((path, line))
        try:
            lines = read_repository_source(root, path).splitlines()
        except (OSError, ValueError, RuntimeError, SyntaxError):
            continue
        if not 1 <= line <= len(lines):
            continue
        start = max(1, line - 14)
        window = lines[start - 1:line + 14]
        for code in [lines[line - 1], *reversed(lines[start - 1:line - 1])]:
            for name in SYMBOL.findall(code) + _CALL.findall(code):
                if name not in _COMMON:
                    symbols.setdefault(name, None)
        excerpts.append({"path": path, "line": start, "reason": "guard-window",
                         "text": "\n".join(row if len(row) < 400 else "" for row in window)})
    for path, number, text in _references(root, change, list(symbols)[:32]):
        excerpts.append({"path": path, "line": number, "text": text, "reason": "cross-check"})
        if len(excerpts) >= len(used) + 12:
            break
    return excerpts
