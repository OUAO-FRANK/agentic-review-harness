"""Bounded source evidence from a snapshot. Never import or execute the checkout.

Each edge joins real source locations. A path suggests code to inspect, not a
proof of runtime reachability. Ambiguous imports and dynamic dispatch stay local.
"""

import ast
import posixpath
from collections import defaultdict, deque
from collections.abc import Iterator
from pathlib import PurePosixPath

from .js_paths import JavaScriptPaths
from .python_flow import PythonPaths
from .qualified_flow import index_qualified
from .receiver_flow import ReceiverIndex, receiver_type
from .tree_sitter_context import _GRAMMARS, _language


_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_TRY = (ast.Try, getattr(ast, "TryStar", ast.Try))
_EXIT = (ast.Return, ast.Raise, ast.Continue, ast.Break)
_Site = tuple[str, int]
MAX_SOURCE_BYTES = 512_000


class FlowIndex:
    def __init__(self):
        self.lines: dict[str, list[str]] = {}
        self.observations: dict[_Site, list[dict]] = defaultdict(list)
        self.links: dict[_Site, dict[_Site, None]] = defaultdict(dict)
        self._paths = PythonPaths()

    def paths_for(self, path: str, line: int, *, limit: int = 1400) -> str:
        """Return directed evidence only. Never fall back to adjacent lines."""
        if not isinstance(path, str) or type(line) is not int or limit <= 0:
            return ""
        return self._paths.render(self.lines, (path, line), limit)

    def path_sites(self, path: str, line: int) -> list[_Site]:
        """Distinct sources in witness order, excluding the anchor and incidental neighbors."""
        if not isinstance(path, str) or type(line) is not int:
            return []
        start = path, line
        sites = {}
        for parts in self._paths.witnesses(start):
            for item in parts:
                if isinstance(item, tuple) and item != start:
                    sites[item] = None
                    if len(sites) == 12:
                        return list(sites)
        return list(sites)

    def _link(self, src: _Site, dst: _Site, *, both=False):
        if src != dst and len(self.links[src]) < 24:
            self.links[src][dst] = None
        if both:
            self._link(dst, src)

    def _prefer(self, src: _Site, *targets: _Site):
        """Keep high-confidence evidence ahead of incidental neighbors within the same cap."""
        neighbors = self.links[src]
        self.links[src] = {}
        for site in (*targets, *neighbors):
            self._link(src, site)

    def sites(self, path: str, line: int) -> Iterator[_Site]:
        """Yield the anchor first and up to 79 unique locations within five hops."""
        if not isinstance(path, str) or type(line) is not int or not 1 <= line <= len(self.lines.get(path, ())):
            return
        start = (path, line)
        if not self.links.get(start):
            yield start
            for gap in range(1, 6):
                for number in (line - gap, line + gap):
                    if 1 <= number <= len(self.lines[path]):
                        yield path, number
            return
        pending = deque([(start, 0)])
        seen = {start}
        while pending:
            site, depth = pending.popleft()
            yield site
            if depth == 5:
                continue
            for neighbor in self.links.get(site, ()):
                if neighbor not in seen and len(seen) < 80:
                    seen.add(neighbor)
                    pending.append((neighbor, depth + 1))

    def context(self, path: str, line: int, *, limit: int = 1800) -> str:
        """Return the anchor and nearby evidence, with 1-based lines and a character cap."""
        if limit <= 0:
            return ""
        rows = []
        for file, number in self.sites(path, line):
            text = self.lines[file][number - 1]
            row = f"{file}:{number} {text}"
            if len(row) > min(400, limit):
                if rows or limit <= len(f"{file}:{number} "):
                    continue
                row = row[:min(400, limit) - 1] + "…"
            rows.append(row)
            limit -= len(row) + 1
            if limit <= 0:
                break
        return "\n".join(rows)


def _imports(path, body):
    """Resolve explicit imports only, including package-relative and src/ layouts."""
    parts = PurePosixPath(path.removeprefix("src/")).with_suffix("").parts
    module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
    aliases = {}
    ambiguous = set()

    def bind(name, ref, location):
        if name in aliases and aliases[name][0] != ref:
            ambiguous.add(name)
        aliases[name] = (ref, location)

    for stmt in body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                base = alias.name.partition(".")[0]
                bind(alias.asname or base, alias.name if alias.asname else base, stmt.lineno)
        elif isinstance(stmt, ast.ImportFrom) and stmt.level < len(parts):
            package = list(parts[:-stmt.level]) if stmt.level else []
            if stmt.module:
                package.append(stmt.module)
            for alias in stmt.names:
                bind(alias.asname or alias.name, ".".join(package + [alias.name]), stmt.lineno)
    return module, aliases, ambiguous


def _expression_nodes(stmt):
    """Visit the header or expression without descending into separate blocks."""
    stack = [stmt]
    while stack:
        node = stack.pop()
        yield node
        for item in ast.iter_child_nodes(node):
            if not isinstance(item, (ast.stmt, ast.ExceptHandler, ast.match_case, ast.Lambda)):
                stack.append(item)


def _target(expr, module, aliases, shadowed):
    names = []
    while isinstance(expr, ast.Attribute):
        names.append(expr.attr)
        expr = expr.value
    if not isinstance(expr, ast.Name) or expr.id in shadowed:
        return None
    if expr.id in aliases:
        root, location = aliases[expr.id]
        return ".".join([root, *reversed(names)]), location
    if not names:
        return f"{module}.{expr.id}", None
    return None


def _rebindings(scope):
    """Decline to resolve calls through names reassigned or rebound in this scope."""
    pending = list(scope.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (*_FUNCTION, ast.ClassDef)):
            if not isinstance(scope, ast.Module) or isinstance(node, ast.ClassDef):
                yield node.name
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if not isinstance(scope, ast.Module):
                for item in node.names:
                    yield item.asname or item.name.split(".")[0]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            yield node.id
        elif not isinstance(node, ast.Lambda):
            if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                yield node.name
            pending.extend(ast.iter_child_nodes(node))


def _merge(values, alternate):
    # Keep a small set of possible definitions at control-flow joins.
    for name, origins in alternate.items():
        if values.get(name) != origins:
            values[name] = tuple(dict.fromkeys(origins + values.get(name, ())))[:4]


def _index_python(index, path, tree, definitions, calls):
    module, aliases, ambiguous = _imports(path, tree.body)
    rebound = set(_rebindings(tree)) | ambiguous
    for node in tree.body:
        if isinstance(node, _FUNCTION):
            aliases.pop(node.name, None)
            if node.name not in rebound:
                definitions[f"{module}.{node.name}"].append((path, node.lineno))

    def link(start, end, *, both=False):
        if start and end:
            index._link((path, start), (path, end), both=both)

    def scope(node, inherited):
        header = getattr(node, "lineno", None)
        args = [item.arg for item in ast.walk(node.args) if isinstance(item, ast.arg)] if header else []
        shadowed = inherited.union(args)
        if header:
            shadowed.update(_rebindings(node))

        index._paths.scope(path, node, args, _expression_nodes,
                           lambda expr: _target(expr, module, aliases, shadowed))

        def block(statements, values, guard):
            early_exit = None
            for stmt in statements:
                if isinstance(stmt, (*_FUNCTION, ast.ClassDef, ast.Import, ast.ImportFrom)):
                    continue
                line = stmt.lineno
                effect = isinstance(stmt, ast.Expr) and isinstance(stmt.value, (ast.Await, ast.Call))
                link(line, header, both=effect or isinstance(stmt, ast.Return))
                link(line, guard, both=isinstance(stmt, _EXIT))
                link(line, early_exit)
                stores = set()
                for item in _expression_nodes(stmt):
                    if isinstance(item, (ast.Call, ast.Name)):
                        link(line, item.lineno, both=True)
                    if isinstance(item, ast.Call):
                        target = _target(item.func, module, aliases, shadowed)
                        if target:
                            name, location = target
                            calls.append(((path, line), name, location))
                    elif isinstance(item, ast.Name):
                        if isinstance(item.ctx, ast.Store):
                            stores.add(item.id)
                            if not isinstance(stmt, ast.AugAssign):
                                continue
                        for source in values.get(item.id, ()):
                            link(line, source, both=True)
                for name in stores:
                    values[name] = (line,)

                if isinstance(stmt, _TRY):
                    before = values.copy()
                    block(stmt.body, values, line)
                    block(stmt.orelse, values, line)
                    for handler in stmt.handlers:
                        link(line, handler.lineno, both=True)
                        link(handler.lineno, handler.body[0].lineno)
                        fallback = before.copy()
                        block(handler.body, fallback, handler.lineno)
                        if not isinstance(handler.body[-1], _EXIT):
                            _merge(values, fallback)
                    if stmt.finalbody:
                        link(line, stmt.finalbody[0].lineno)
                    block(stmt.finalbody, values, line)
                elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                    alternate = values.copy()
                    block(stmt.body, values, line)
                    block(stmt.orelse, alternate, line)
                    if isinstance(stmt, ast.If) and isinstance(stmt.body[-1], _EXIT):
                        early_exit = line
                        values.clear()
                        values.update(alternate)
                    elif not stmt.orelse or not isinstance(stmt.orelse[-1], _EXIT):
                        _merge(values, alternate)
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    block(stmt.body, values, line)

        block(node.body, {name: (header,) for name in args}, None)
        return shadowed

    # A closure resolves names through every enclosing function. Class members
    # are not lexical bindings of a method, so only functions extend the set.
    pending = [(tree, rebound)]
    while pending:
        node, inherited = pending.pop()
        if isinstance(node, (ast.Module, *_FUNCTION)):
            inherited = scope(node, inherited)
        pending.extend((child, inherited) for child in ast.iter_child_nodes(node))


_JS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
_JS_SCOPES = {"arrow_function", "function_expression", "function_declaration", "method_definition"}


def js_target(path, specifier, files):
    """Match an explicit relative path or an unambiguous source-root shorthand."""
    if specifier.startswith(("./", "../")):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(path), specifier))
    elif specifier.startswith(("~", "@/")) and path.startswith("src/"):
        tail = specifier[1:].removeprefix("/")
        if any(part in {"", ".", ".."} for part in tail.split("/")):
            return None
        target = "src/" + tail
    else:
        return None
    if target.startswith("../"):
        return None
    if target.endswith(_JS):
        return target if target in files else None
    options = [stem + ext for stem in (target, target + "/index") for ext in _JS if stem + ext in files]
    return options[0] if len(options) == 1 else None


def _nodes(root):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def _js_bindings(root, path, files, exports, receivers):
    """Resolve direct ES imports. No barrel modules or package lookup."""
    imports = defaultdict(list)
    declared = defaultdict(list)
    names = []
    for stmt in root.named_children:
        if stmt.type == "import_statement":
            source = stmt.child_by_field_name("source")
            if not source:
                continue
            target = js_target(path, source.text.decode()[1:-1], files)
            if not target:
                continue
            type_only = any(c.type == "type" for c in stmt.children)
            for spec in _nodes(stmt):
                if spec.type == "identifier" and spec.parent.type in {"import_clause", "namespace_import"}:
                    name = b"default" if spec.parent.type == "import_clause" else None
                    imports[spec.text].append(((target, name), spec.start_point.row + 1, type_only))
                if spec.type == "import_specifier":
                    name = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias") or name
                    only = type_only or spec.children[0].type == "type"
                    imports[alias.text].append(((target, name.text), spec.start_point.row + 1, only))
            continue

        exposed = stmt.type == "export_statement"
        if exposed and (stmt.child_by_field_name("source") or any(c.type == "type" for c in stmt.children)):
            continue
        decl = stmt.child_by_field_name("declaration") if exposed else stmt
        default = exposed and any(c.type == "default" for c in stmt.children)
        receivers.declaration(path, decl or stmt.child_by_field_name("value"), exposed, default, names)
        if default:
            target = decl or stmt.child_by_field_name("value")
            if target and target.type in _JS_SCOPES:
                exports[path, b"default"].append((path, target.start_point.row + 1))
            elif target and target.type == "identifier":
                names.append((target.text, b"default"))
            continue
        if not decl:
            for spec in _nodes(stmt):
                if spec.type == "export_specifier" and spec.children[0].type != "type":
                    local = spec.child_by_field_name("name")
                    exported = spec.child_by_field_name("alias") or local
                    names.append((local.text, exported.text))
            continue
        if decl.type == "function_declaration":
            functions = [decl]
        elif decl.type == "lexical_declaration" and decl.children[0].type == "const":
            functions = [v for v in decl.named_children if (value := v.child_by_field_name("value"))
                         and value.type in _JS_SCOPES]
        else:
            continue
        for func in functions:
            identifier = func.child_by_field_name("name")
            if identifier and identifier.type == "identifier":
                declared[identifier.text].append((path, func.start_point.row + 1))
                if exposed:
                    names.append((identifier.text, identifier.text))
    for local, exported in names:
        exports[path, exported].extend(declared[local])
        receivers.exports[path, exported].append(local)
    unique = {name: items[0] for name, items in imports.items() if len(items) == 1}
    receivers.types[path] = {name: (target, only) for name, (target, _, only) in unique.items()}
    return {name: (target, line) for name, (target, line, only) in unique.items() if not only}


def _syntax_tree(path, source):
    try:
        from tree_sitter import Parser

        suffix = PurePosixPath(path).suffix
        root = Parser(_language(*_GRAMMARS[suffix])).parse(source.encode()).root_node
    except (ImportError, OSError, RuntimeError, ValueError):
        return
    return None if root.has_error else root


def _index_js(index, path, source, exports, calls, receivers, paths):
    root = _syntax_tree(path, source)
    if not root:
        return
    imports = _js_bindings(root, path, index.lines, exports, receivers)
    # Collect lexical names before resolving any calls, even before a local declaration.
    scopes = [(root, frozenset(), {}, None)]
    while scopes:
        scope, inherited, outer_types, owner = scopes.pop()
        header = (path, scope.start_point.row + 1) if scope != root else None
        if scope.type != "arrow_function":
            owner = receivers.owner(scope)
        shadowed = set()
        types, member_calls = {}, []
        if scope.type == "arrow_function" and (param := scope.child_by_field_name("parameter")):
            shadowed.add(param.text)
        if scope.type == "function_expression" and (name := scope.child_by_field_name("name")):
            shadowed.add(name.text)
        const = {}
        written = set()
        reads, nested, pending_calls = [], [], []
        stack = [(c, None) for c in reversed(scope.named_children)]
        while stack:
            item, control = stack.pop()
            site = path, item.start_point.row + 1
            kind = item.type
            if kind == "import_statement":
                continue
            if kind == "class_declaration" and scope != root:
                shadowed.add(item.child_by_field_name("name").text)
            if kind in _JS_SCOPES:
                if kind == "function_declaration":
                    shadowed.add(item.child_by_field_name("name").text)
                nested.append(item)
                continue
            if kind in {"required_parameter", "optional_parameter", "variable_declarator", "assignment_expression"}:
                name = (item.child_by_field_name("pattern") or item.child_by_field_name("name")
                        or item.child_by_field_name("left"))
                if name and name.type == "identifier":
                    types[name.text] = None if name.text in types else receiver_type(item)
            if kind in {"formal_parameters", "variable_declarator", "catch_clause", "assignment_expression"}:
                target = item if kind == "formal_parameters" else (
                    item.child_by_field_name("name") or item.child_by_field_name("parameter")
                    or item.child_by_field_name("left"))
                if target:
                    bindings = {n.text for n in _nodes(target)
                                if n.type in ("identifier", "shorthand_property_identifier_pattern")}
                    shadowed.update(bindings)
                    if (kind == "variable_declarator" and target.type == "identifier"
                            and item.parent.children[0].type == "const"):
                        name = target.text
                        const[name] = None if name in const else item
                    elif kind != "formal_parameters":
                        written.update(bindings)
            if kind in {"update_expression", "augmented_assignment_expression"}:
                operand = item.child_by_field_name("argument") or item.child_by_field_name("left")
                if operand and operand.type == "identifier":
                    written.add(operand.text)
                    shadowed.add(operand.text)
            if kind == "identifier":
                reads.append((item.text, site))
            if kind == "call_expression":
                callee = item.child_by_field_name("function")
                member = None
                if callee.type == "member_expression":
                    member = callee.child_by_field_name("property").text
                    callee = callee.child_by_field_name("object")
                    member_calls.append((site, callee, member))
                if callee.type == "identifier" and callee.text in imports:
                    (target, symbol), location = imports[callee.text]
                    if (symbol is None) == (member is not None):
                        pending_calls.append((site, callee.text, (target, symbol or member), location, item))
            if owner and kind in {"call_expression", "assignment_expression"}:
                receivers.effect(index, owner, header, site, item)
            if kind in {"return_statement", "throw_statement", "if_statement", "try_statement",
                        "catch_clause", "finally_clause", "call_expression", "variable_declarator"}:
                if header:
                    index._link(site, header, both=kind in ("return_statement", "throw_statement"))
                if control:
                    index._link(site, control, both=True)
                if kind in ("if_statement", "try_statement", "catch_clause", "variable_declarator"):
                    control = site
            stack.extend((c, control) for c in reversed(item.named_children))

        for name, site in reads:
            if origin := const.get(name):
                index._link(site, (path, origin.start_point.row + 1), both=True)
        types.update((name, value) for name, value in outer_types.items() if name not in shadowed)
        shadowed.update(inherited)
        for site, callee, member in member_calls:
            receivers.call(site, owner, callee, member, imports, types, shadowed)
        live_calls = []
        for site, name, target, location, item in pending_calls:
            if name not in shadowed:
                calls.append((site, target, location))
                live_calls.append((site, target, item))
        paths.scope(path, scope, reads, const, written, live_calls)
        scopes.extend((child, shadowed, types, owner) for child in nested)


def _go_imports(root, packages):
    imports = defaultdict(list)
    for statement in root.named_children:
        if statement.type != "import_declaration":
            continue
        for spec in _nodes(statement):
            if spec.type != "import_spec":
                continue
            name = spec.child_by_field_name("name")
            target = spec.child_by_field_name("path").text[1:-1].decode()
            # A checkout need not include go.mod. Only match a complete
            # repository-relative directory, never the package basename alone.
            candidates = [(directory, package) for directory, package in packages
                          if directory and ("/" + target).endswith("/" + directory)]
            if len(candidates) == 1:
                directory, package = candidates[0]
                alias = name.text if name else package
                imports[alias].append((directory, package, spec.start_point.row + 1))
    return {name: entries[0] for name, entries in imports.items() if len(entries) == 1}


def _index_go(index, sources, definitions, calls):
    roots = {}
    packages = {}
    for path in index.lines:
        if not path.endswith(".go") or not (root := _syntax_tree(path, sources[path])):
            continue
        clause = next((c for c in root.named_children if c.type == "package_clause"), None)
        if clause:
            roots[path] = root, (posixpath.dirname(path), clause.named_children[0].text)
            if not path.endswith("_test.go"):
                packages[roots[path][1]] = None

    for path, (root, package) in roots.items():
        imports = _go_imports(root, packages)
        for fn in root.named_children:
            if fn.type not in {"function_declaration", "method_declaration"}:
                continue
            header = path, fn.start_point.row + 1
            if fn.type == "function_declaration":
                definitions["go", *package, fn.child_by_field_name("name").text].append(header)
            shadowed, pending = set(), []
            for node in _nodes(fn):
                kind = node.type
                if kind in {"parameter_declaration", "variadic_parameter_declaration", "var_spec", "const_spec"}:
                    shadowed.update(n.text for n in node.children_by_field_name("name"))
                if kind in {"short_var_declaration", "range_clause"} and (lhs := node.child_by_field_name("left")):
                    shadowed.update(n.text for n in lhs.named_children if n.type == "identifier")
                site = path, node.start_point.row + 1
                if kind in {"return_statement", "if_statement", "call_expression", "defer_statement",
                            "short_var_declaration", "assignment_statement", "go_statement"}:
                    index._link(site, header, both=True)
                if kind != "call_expression":
                    continue
                callee = node.child_by_field_name("function")
                if callee.type == "identifier":
                    pending.append((callee.text, site, ("go", *package, callee.text), None))
                elif callee.type == "selector_expression":
                    receiver = callee.child_by_field_name("operand")
                    field = callee.child_by_field_name("field").text
                    if receiver.type == "identifier" and receiver.text in imports and field[:1].isupper():
                        directory, name, line = imports[receiver.text]
                        pending.append((receiver.text, site, ("go", directory, name, field), line))
            for receiver, site, target, line in pending:
                if receiver not in shadowed:
                    calls.append((site, target, line))


def build_flow(sources: dict[str, str], *, changed=()) -> FlowIndex:
    """Index prioritized files once. Syntax failures and other languages use local lines."""
    index = FlowIndex()
    definitions = defaultdict(list)
    calls = []
    remaining = 4_000_000
    for path, source in sources.items():
        if len(index.lines) >= 512 or remaining <= 0:
            break
        cap = MAX_SOURCE_BYTES if path in changed else 300_000
        if len(source) > min(remaining, cap):
            continue
        size = len(source.encode("utf-8", errors="replace"))
        if size > min(remaining, cap):
            continue
        remaining -= size
        index.lines[path] = source.splitlines()
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source, filename=path)
        except (SyntaxError, RecursionError):
            continue
        _index_python(index, path, tree, definitions, calls)

    index._paths.resolve(definitions)
    receivers = ReceiverIndex()
    js_paths = JavaScriptPaths(index._paths)
    for path in index.lines:
        if PurePosixPath(path).suffix in _JS:
            _index_js(index, path, sources[path], definitions, calls, receivers, js_paths)
    js_paths.resolve(definitions)
    receivers.link(index)
    _index_go(index, sources, definitions, calls)
    index_qualified(index, sources)

    for site, name, imported in calls:
        locations = definitions.get(name, ())
        if len(locations) == 1:
            index._link(site, locations[0], both=True)
            if imported:
                index._link(site, (site[0], imported))
    return index
