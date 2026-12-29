"""Conservative retrieval links for languages without a bundled grammar.

Scan balanced source blocks and explicit package, type and function names.
Never infer a target by searching for a method name across the checkout.
"""

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from pathlib import PurePosixPath


_FAMILIES = {".java": "jvm", ".kt": "jvm", ".kts": "jvm", ".cs": "cs", ".swift": "swift", ".php": "php"}
_LITERAL = re.compile(
    r'//[^\n]*|/\*.*?(?:\*/|\Z)|""".*?(?:"""|\Z)|"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'", re.S,
)
_PACKAGE = re.compile(r"\b(?:package|namespace)\s+([\w.\\]+)")
_IMPORT = re.compile(
    r"\b(import|using|use)\s+(?:(static|function)\s+)?(?:(\w+)\s*=\s*)?"
    r"([\w.\\]+)(?:[ \t]+as\s+(\w+))?[ \t]*(?=;|$)", re.M,
)
_TYPE = re.compile(r"\b(?:class|struct|object|interface|enum)\s+(\w+)[^;{}]*\{")
_FUNCTION = re.compile(
    r"\b([a-zA-Z_]\w*)\s*\(([^(){};]*)\)\s*(?:(?:throws\s+|:|->)[^;{}=\n]*)?(\{|=>|=)"
)
_CALL = re.compile(r"(?<![.$:\w])(?:(\w+)\s*(?:\.|::)\s*)?(\w+)\s*\(")
_EXPR_END = re.compile(r"[;\n}]|\Z")
_EFFECT = re.compile(r"\b(?:return|throw|if|guard|catch|finally|await)\b|\w+\s*\(")
_CONTROL = {"if", "for", "while", "when", "switch", "catch", "using", "lock", "synchronized", "return"}


def _qualified(*parts):
    return ".".join(part for part in parts if part)


def _blocks(text):
    """Return closing positions and the innermost enclosing block at each brace."""
    stack, pairs, enclosing = [], {}, {}
    for m in re.finditer(r"[{}]", text):
        if m[0] == "{":
            stack.append(m.start())
        elif not stack:
            return None, None
        else:
            start = stack.pop()
            pairs[start] = m.start()
        enclosing[m.start()] = stack[-1] if stack else None
    return (None, None) if stack else (pairs, enclosing)


def _bindings(text, line):
    aliases, namespaces = defaultdict(list), {}
    for m in _IMPORT.finditer(text):
        keyword, modifier, name, target, alias = m.groups()
        target = target.replace("\\", ".").strip(".")
        if keyword == "using" and not name:
            namespaces[target, modifier == "static"] = line(m.start())
        else:
            aliases[alias or name or target.split(".")[-1]].append((target, line(m.start())))
    return aliases, namespaces


def _receivers(params, code):
    """Only use simple explicitly typed parameters or local variables."""
    types = defaultdict(set)
    for match in re.finditer(r"\b([A-Z]\w*)\??\s+(\w+)\s*(?=[,;=)]|$)", params + ")\n" + code):
        types[match[2]].add(match[1])
    for match in re.finditer(r"\b(\w+)\s*:\s*([A-Z]\w*)\b", params):
        types[match[1]].add(match[2])
    return types


def _targets(receiver, name, types, owner, package, aliases, namespaces):
    if receiver in {"self", "this"}:
        return [(_qualified(package, owner, name), None)] if owner else []
    if receiver in types:
        if len(types[receiver]) != 1:
            return []
        receiver = next(iter(types[receiver]))
    root = receiver or name
    if root in aliases:
        if len(aliases[root]) != 1:
            return []
        target, imported = aliases[root][0]
        return [(_qualified(target, name) if receiver else target, imported)]
    if receiver and not receiver[0].isupper():
        return []
    suffix = _qualified(receiver, name)
    options = [(_qualified(package, suffix), None)]
    if not receiver and owner:
        options.append((_qualified(package, owner, name), None))
    for (namespace, static), line in namespaces.items():
        if static == (receiver is None):
            options.append((_qualified(namespace, suffix), line))
    return options


def _scan(index, path, source, family, definitions, calls):
    text = _LITERAL.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), source)
    packages = _PACKAGE.findall(text)
    if len(packages) > 1:
        return
    package = packages[0].replace("\\", ".") if packages else ""
    breaks = [m.start() for m in re.finditer("\n", text)]

    def line(pos):
        return bisect_left(breaks, pos) + 1

    pairs, enclosing = _blocks(text)
    if pairs is None:
        return
    aliases, namespaces = _bindings(text, line)
    owners = {match.end() - 1: match[1] for match in _TYPE.finditer(text)}
    braces = list(enclosing)
    end = -1
    for match in _FUNCTION.finditer(text):
        name, params, marker = match.groups()
        if match.start() < end or name in _CONTROL or match.end() - 1 in owners:
            continue
        prefix = text[max(0, match.start() - 64):match.start()]
        if not re.search(r"[\w>?\]]\s+$", prefix):
            continue
        previous = bisect_right(braces, match.start()) - 1
        parent = enclosing[braces[previous]] if previous >= 0 else None
        owner = owners.get(parent)
        if not owner and not re.search(r"\b(?:fun|function|func)\s+$", prefix):
            continue
        start = match.end()
        if marker == "{":
            end = pairs[start - 1]
        else:
            end = _EXPR_END.search(text, start).start()
        header = path, line(match.start())
        definitions[family, _qualified(package, owner, name)].append(header)
        body = text[start:end]
        types = _receivers(params, body)
        bound = set(re.findall(r"\b(?:val|var|let|fun|func)\s+(\w+)\b", body))
        bound.update(re.findall(r"\b(\w+)\s*:", params))
        bound.update(types)
        for call in _CALL.finditer(body):
            receiver, method = call.groups()
            if method in _CONTROL or (not receiver and method in bound):
                continue
            if receiver in bound and receiver not in types:
                continue
            options = _targets(receiver, method, types, owner, package, aliases, namespaces)
            calls.append(((path, line(start + call.start())), family, options))
        for number in range(header[1] + 1, line(end) + 1):
            statement = index.lines[path][number - 1].strip()
            if statement and statement not in {"{", "}"}:
                # Reserve reverse edges for consumers, exits and guards so
                # long stretches of setup do not crowd callers out of the graph.
                index._link((path, number), header, both=bool(_EFFECT.search(statement)))


def index_qualified(index, sources):
    """Resolve against unique definitions after indexing all candidate files."""
    definitions, calls = defaultdict(list), []
    for path in index.lines:
        family = _FAMILIES.get(PurePosixPath(path).suffix.lower())
        if family:
            _scan(index, path, sources[path], family, definitions, calls)
    for site, family, options in calls:
        targets = [(target, line) for name, line in options for target in definitions.get((family, name), ())]
        if len(targets) == 1:
            target, imported = targets[0]
            index._link(site, target, both=True)
            if imported:
                index._link(site, (site[0], imported))
