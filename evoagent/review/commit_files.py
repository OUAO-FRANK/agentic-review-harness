"""Check the single-page file-list contract of Octokit's Get a commit.

Only handle the statically traceable path from a first-page helper through a
filename set to a newly introduced intersection. Never execute checkout code.
"""

import re
from collections import Counter, defaultdict
from pathlib import Path

from ..models import Finding, Severity
from ..repository_tools import read_repository_source
from .flow import _JS, _syntax_tree


DOC = "https://docs.github.com/en/rest/commits/commits#get-a-commit"
# The JSON files field is paged at 300 even for successful responses.
PAGE_SIZE = 300
_FETCH = re.compile(
    r"const(?:\{data(?::(\w+))?\}| (\w+))=await \w+(?:\.rest)?\.repos\.getCommit\(\{([^{};]+)\}\)"
)
_BATCH = re.compile(
    r"const (\w+)=await Promise\.all\(\w+\.map\((\w+)=>(\w+)\(([^();]+)\)\)\)"
)
_FILTER = re.compile(
    r"(?:const (\w+)=|return )(\w+)\.filter\((\w+)=>(\w+)\.(has|includes)\(\3\)\)"
)


def _statements(block):
    return [node for node in block.named_children if node.type not in {"comment", "empty_statement"}]


def _functions(root):
    """Inspect module-level bindings only. Nested declarations are separate scopes."""
    for node in root.named_children:
        if node.type == "export_statement":
            node = node.child_by_field_name("declaration")
        if not node:
            continue
        if node.type == "function_declaration":
            name = node.child_by_field_name("name")
        elif node.type == "lexical_declaration" and node.children[0].type == "const" and node.named_child_count == 1:
            variable = node.named_children[0]
            name = variable.child_by_field_name("name")
            node = variable.child_by_field_name("value")
            if not node or node.type not in {"arrow_function", "function_expression"}:
                continue
        else:
            continue
        body = node.child_by_field_name("body")
        if name and name.type == "identifier" and body and body.type == "statement_block":
            yield name.text.decode(), node


def _shape(stmt):
    """Normalize layout only within a parsed statement, preserving identifiers."""
    text = re.sub(r"\(\s*(\w+)\s*\)\s*=>", r"\1=>", stmt.text.decode())
    return re.sub(r"(?<!\w) | (?!\w)", "", " ".join(text.split())).rstrip(";")


def _single_page_reader(body):
    if isinstance(body, str):
        root = _syntax_tree("reader.js", body)
        functions = list(_functions(root)) if root else []
        if len(functions) != 1:
            return None
        body = functions[0]
    name, function = body
    statements = _statements(function.child_by_field_name("body"))
    # A catch block handles errors only. Require an unguarded successful path.
    if len(statements) == 1 and statements[0].type == "try_statement":
        if statements[0].child_by_field_name("finalizer"):
            return None
        statements = _statements(statements[0].child_by_field_name("body"))
    if len(statements) < 2 or statements[-1].type != "return_statement":
        return None
    if any(s.type != "lexical_declaration" or b"getCommit" in s.text for s in statements[:-2]):
        return None
    request = _FETCH.fullmatch(_shape(statements[-2]))
    if not request or re.search(r"\b(?:page|paginate|headers|per_page|mediaType)\b|\.\.\.|\[", request[3]):
        return None
    data = (request[2] + ".data") if request[2] else (request[1] or "data")
    files = re.escape(data + ".files")
    projection = rf"{files}\.map\((\w+)=>\1\.filename\)"
    result = _shape(statements[-1]).removeprefix("return ")
    if re.fullmatch(projection, result) or re.fullmatch(rf"{files}\?{projection}:\[\]", result):
        return name
    return None


def _collection(setup, collection, op):
    """Match the contiguous statements that actually populate the filtered collection."""
    if len(setup) < 2:
        return None
    if batch := _BATCH.fullmatch(_shape(setup[-2])):
        flat = f"{batch[1]}.flat()"
        expected = f"new Set({flat})" if op == "has" else flat
        if _shape(setup[-1]) == f"const {collection}={expected}":
            return batch
    if op != "has":
        return None
    steps = setup
    if setup[-1].type == "try_statement":
        if setup[-1].child_by_field_name("finalizer"):
            return None
        inner = _statements(setup[-1].child_by_field_name("body"))
        if len(inner) == 1 and inner[0].type == "for_statement":
            inner = _statements(inner[0].child_by_field_name("body"))
            # A batch may first slice its inputs from the selected commits.
            if inner and re.fullmatch(r"const \w+=\w+\.slice\([^()]+\)", _shape(inner[0])):
                inner = inner[1:]
        if len(inner) != 2:
            return None
        steps = [setup[-2], *inner]
    if len(steps) < 3:
        return None
    first, second, loop = map(_shape, steps[-3:])
    empty = f"const {collection}=new Set()"
    batch = _BATCH.fullmatch(second if first == empty else first)
    if batch and empty in (first, second) and re.fullmatch(
        rf"for\(const (\w+) of {batch[1]}\)\{{for\(const (\w+) of \1\)\{{{collection}\.add\(\2\);?\}}\}}", loop,
    ):
        return batch
    return None


def _returns(stmt, result):
    shape = _shape(stmt)
    if shape == f"return {result}":
        return True
    obj = re.fullmatch(r"return\{([\w.:,]+)\}", shape)
    if not obj:
        return False
    fields = [field.split(":") for field in obj[1].rstrip(",").split(",")]
    return (all(len(f) <= 2 and f[0].isidentifier() for f in fields)
            and len({f[0] for f in fields}) == len(fields) and any(f[-1] == result for f in fields))


def _consumer(function, readers):
    """Follow batch -> flatten/loop -> membership -> returned value, in order."""
    statements = _statements(function.child_by_field_name("body"))
    if len(statements) < 3 or statements[-1].type != "return_statement":
        return
    pos = -1 if _FILTER.fullmatch(_shape(statements[-1])) else -2
    test = _FILTER.fullmatch(_shape(statements[pos]))
    if not test or (pos == -2 and not _returns(statements[-1], test[1])):
        return
    _, paths, _, collection, op = test.groups()
    batch = _collection(statements[:pos], collection, op)
    if not batch:
        return
    _, item, name, args = batch.groups()
    if name not in readers or not re.search(rf"\b{item}\b", args):
        return
    params = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
    if params and re.search(rf"\b{name}\b", params.text.decode()):
        return
    if re.search(rf"\b(?:let|const|var|function)\s+{name}\b|\b(?:paginate|per_page|headers|page|300)\b",
                 function.text.decode()):
        return
    yield statements[pos], readers[name], name, collection, paths


def incomplete_file_sets(root, parsed):
    """Produce a source-anchored observation only for a proved consumer on a changed line."""
    results = []
    changes = defaultdict(dict)
    for item in parsed.added_lines:
        if item.path.endswith(_JS):
            changes[item.path][item.line] = item
    for path, added in changes.items():
        if not any(re.search(r"\b(?:filter|has|includes)\b", item.content) for item in added.values()):
            continue
        try:
            source = read_repository_source(Path(root).resolve(), path)
        except (OSError, ValueError, RuntimeError):
            continue
        if "getCommit" not in source or not (tree := _syntax_tree(path, source)):
            continue
        lines = source.splitlines()
        functions = list(_functions(tree))
        counts = Counter(name for name, _ in functions)
        readers = {name: fn for name, fn in functions if counts[name] == 1 and _single_page_reader((name, fn))}
        if not readers:
            continue
        for _, fn in functions:
            for stmt, reader, name, collection, paths in _consumer(fn, readers):
                item = next((added[n] for n in range(stmt.start_point.row + 1, stmt.end_point.row + 2)
                             if n in added and lines[n - 1] == added[n].content
                             and re.search(r"\b(?:filter|has|includes)\b", added[n].content)), None)
                if not item:
                    continue
                start, end = reader.start_point.row + 1, reader.end_point.row + 1
                results.append(Finding(
                    rule_id="COMMIT-FILE-PAGINATION", severity=Severity.MEDIUM, path=item.path, line=item.line,
                    evidence=item.content, source="contract-check",
                    title="Filtering with the first commit page loses changed files",
                    explanation=(
                        f"{name} reads a single successful Get a commit response (lines {start}-{end}). "
                        f"Only the first {PAGE_SIZE} filenames reach {collection}. A path unique to page two "
                        f"of a retained commit is present in {paths} but the membership test drops it. "
                        f"A request-error fallback does not run for HTTP 200. {DOC}"
                    ),
                    fix="Follow all file pages. Fall back to the complete PR list when completeness cannot be established.",
                    test=f"Compare {PAGE_SIZE} and {PAGE_SIZE + 1} files in one retained commit. Keep the final path.",
                ))
    return results
