"""Read bounded, numbered evidence from the same source snapshot as the patch."""
from collections import defaultdict
from itertools import islice
import ast
import re


_SCRIPT = re.compile(r"(?<![\w./])(?:\./)?([\w.-]+(?:/[\w.-]+)*\.(?:sh|bash|py|mjs|js|ts|ps1))\b")
_MODULE = re.compile(r"""(?:\bfrom\s*|\brequire\(\s*|\bimport\s*)['"]([^'"]+)['"]""")
_RUNTIME = re.compile(r'\bFROM\s+\S+|"(?:node|python|engines)"\s*:|\brequires-python\s*=')
_PROBES = (
    (r"\.(?:send(?:_json|_text)?|broadcast|publish)\s*\(",
     "Compare an unavailable transport, a slow recipient and an unserializable message. "
     "Trace silent loss, recipient eviction and sequential wait time separately."),
    (r"\bas\s+[ui](?:8|16|32)\b",
     "Check conversion before range validation. Replay one above the target maximum, then use the "
     "converted value at the exact subsequent guard."),
    (r"\bsort\s+-\w*V\b",
     "Check behavior on a supported OS with an unsupported option. Follow status through any pipeline."),
    (r"\.get\(.+?\)\s*\.get\(",
     "Compare an absent key, explicit None and an older scalar. Which expression actually throws first?"),
    (r"\b(?:console\.log|print|echo|grep|validate|verify)\b",
     "Test malformed, absent and stale-but-valid fields. Which commands change exit status? "
     "Compare sibling checks and agreement across outputs, including partial updates."),
    (r"\.(?:on|once|addEventListener|subscribe|then)\s*\(|\bawait\b",
     "Simulate an early event and a second event before completion. Track concurrent updates, stale "
     "snapshots, repeated registration, missing cleanup, and fall-through before a callback runs."),
    (r"\.(?:init|start|register|clear|reset|mount|attach|enable|disable)\s*\(",
     "Find the actual implementation, required dispatch API, repeated setup vs teardown and readers "
     "of cleared state. Check the failure path and mutually exclusive items during transitions."),
    (r"\b(?:resolve\w*|parse\w*|download\w*|new URL|match|split|includes|filter)\s*\(",
     "Trace every parsed field through the returned type to the actual consumer. Compare two valid "
     "inputs differing only in one field, alternative variants and valid names near a rejected case."),
    (r"\bif\s*\([^)]*\.\w+\s*\)",
     "Compare missing, zero, false and empty string. Does the fallback preserve the same result type?"),
    (r"\b(?:tmpdir|mktemp|tempdir|tempfile|cacheDir)\b",
     "Compare overlapping operations on different inputs sharing a derived name. Locate the actual write."),
)


def boundary_facts(path, lines, changed):
    """Propose inputs for specific operations. The caller must still establish reachability."""
    if path.endswith(".py"):
        if not any(".get(" in lines[n - 1] for n in changed):
            return
        try:
            tree = ast.parse("\n".join(lines))
        except (SyntaxError, RecursionError):
            return
        for outer in ast.walk(tree):
            if not (isinstance(outer, ast.Call) and isinstance(outer.func, ast.Attribute)
                    and outer.func.attr == "get" and outer.lineno in changed):
                continue
            inner = outer.func.value
            if not (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "get" and len(inner.args) == 2
                    and isinstance(inner.args[1], ast.Dict) and isinstance(inner.args[0], ast.Constant)
                    and isinstance(inner.args[0].value, str)):
                continue
            key = repr(inner.args[0].value)[:80]
            yield dict(kind="nullable", line=outer.lineno, related=[],
                       fact=f"When {key} exists with None, dict.get ignores its default and the second "
                            "lookup raises AttributeError. Establish whether the producer permits None.")
    elif path.endswith((".yml", ".yaml")):
        for n in sorted(changed):
            line = lines[n - 1]
            if "console.log(" not in line or "node -e" not in line or re.search(
                    r"\b(throw|assert|exit|if|return)\b|^\s*#", line):
                continue
            fields = set(re.findall(r"\.(\w+)\b(?!\s*\()", line))
            for m in range(n - 1, max(0, n - 12), -1):
                prior = lines[m - 1]
                if prior.lstrip().startswith(("- ", "run:")):
                    break
                if "node -e" not in prior or not re.search(r"\b(throw|assert|exit)\b", prior):
                    continue
                common = fields.intersection(re.findall(r"\.(\w+)\b", prior)) - {"log", "json", "js", "exit"}
                if common:
                    yield dict(kind="unchecked", line=n, related=[m],
                               fact=f"An adjacent command rejects invalid {min(common)} values. "
                                    "This command logs the field without making a malformed value fail.")
                    break


def imports(path, source, tracked):
    """Select explicitly referenced dependencies before spending the index on unrelated files."""
    if path.endswith((".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs")):
        from .flow import js_target
        for spec in dict.fromkeys(_MODULE.findall(source)):
            target = js_target(path, spec, tracked)
            if target:
                yield target
    if path.endswith((".yaml", ".yml", ".sh", ".bash", ".ps1")):
        for script in _SCRIPT.findall(source):
            if script in tracked:
                yield script


def _format(flow, path, line):
    return f"{path}:{line} {flow.lines[path][line - 1].strip()[:260]}"


def leads(scope, flow, excerpt):
    """Spend a separate small allowance on cross-file paths and runtime constraints."""
    selected = {}
    for text in (row.content for row in scope.values()):
        for pattern, question in _PROBES:
            if re.search(pattern, text):
                selected.setdefault(question, None)
    output = list(selected)
    if re.search(r"\b(?:node|python|docker)\b", excerpt, re.I):
        for path in ("Dockerfile", "package.json", "pyproject.toml"):
            matched = (i for i, line in enumerate(flow.lines.get(path, ()), 1) if _RUNTIME.search(line))
            output.extend(_format(flow, path, i) for i in islice(matched, 3))
    for script in list(dict.fromkeys(_SCRIPT.findall(excerpt)))[:3]:
        if script not in flow.lines or any(row.path == script for row in scope.values()):
            continue
        body = flow.lines[script]
        ranked = sorted(range(1, len(body) + 1), key=lambda n: (
            not re.search(r"if |exit |throw |return |version|write|raise ", body[n - 1], re.I), n))
        output.extend(_format(flow, script, n) for n in sorted(ranked[:10]) if body[n - 1].strip())
    paths = defaultdict(list)
    seen = set()
    for name, row in scope.items():
        if not flow.links.get((row.path, row.line)):
            continue
        for path, number in flow.sites(row.path, row.line):
            if path == row.path or (path, number) in seen:
                continue
            seen.add((path, number))
            paths[name].append(f"{name} -> {_format(flow, path, number)}")
    # Round robin prevents a single dense caller from hiding all other operations.
    for n in range(8):
        output.extend(rows[n] for rows in paths.values() if n < len(rows))
    if not output:
        return ""
    return "\nTrace leads (verify against source):\n" + "\n".join(output)[:4600]


def _matches(flow, site, symbol, *, definitions_only=False):
    """Search only literal identifiers, ranking definitions and connected sites first."""
    word = re.compile(r"(?<!\w)" + re.escape(symbol) + r"(?!\w)")
    declaration = re.compile(r"\b(?:class|def|function|func|fn|const|let|type|interface)\s+" +
                             re.escape(symbol) + r"\b")
    linked = set(flow.sites(*site))
    candidates = []
    for path, lines in flow.lines.items():
        if not any(symbol in line for line in lines):
            continue
        for number, text in enumerate(lines, 1):
            if (path, number) == site or symbol not in text or not word.search(text):
                continue
            definition = declaration.search(text)
            if definitions_only and not definition:
                continue
            rank = (not definition, (path, number) not in linked, path == site[0])
            candidates.append((rank, path, number))
            if len(candidates) >= 120:
                break
        if len(candidates) >= 120:
            break
    for _, path, line in sorted(candidates)[:4]:
        yield path, line


def investigate(requests, scope, flow, log):
    """Answer up to four grounded questions. A query never grants a proof edge."""
    if not isinstance(requests, list):
        return ""
    answered = set()
    shown = {}
    for query in requests[:12]:
        if not isinstance(query, dict):
            continue
        name, symbol = query.get("anchor"), query.get("symbol")
        row = scope.get(name) if isinstance(name, str) else None
        if not row or not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z_]\w{2,70}", symbol):
            continue
        if symbol not in re.findall(r"\w+", row.content) or (name, symbol) in answered:
            continue
        answered.add((name, symbol))
        sites = list(_matches(flow, (row.path, row.line), symbol))
        log.append(dict(anchor=name, symbol=symbol, matches=len(sites)))
        for path, line in sites:
            for n in range(max(1, line - 2), min(len(flow.lines[path]), line + 5) + 1):
                if flow.lines[path][n - 1].strip():
                    shown[path, n] = _format(flow, path, n)
        if len(answered) == 4:
            break
    return "\n".join(shown.values())[:6800]


def counterevidence(draft, flow):
    """Read the implementation even if discovery made no search request.

    Excerpts are leads for rejecting speculation, never independent proof IDs.
    """
    evidence = draft["evidence"]
    calls = re.findall(r"\b([A-Za-z_]\w{3,})\s*\(", evidence)
    names = [s for s in dict.fromkeys(calls) if s not in {"return", "print", "function", "require"}]
    site = draft["path"], draft["line"]
    locations = (match for name in names[:2] for match in _matches(flow, site, name, definitions_only=True))
    return "\n".join(_format(flow, path, n) for path, i in islice(locations, 3)
                     for n in range(i, min(i + 8, len(flow.lines[path]) + 1)))[:1350]
