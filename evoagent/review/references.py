"""Resolve direct and forwarded calls in an immutable source snapshot.

Only import targets that exist in the supplied snapshot may create an edge.
Dynamic dispatch, shadowing and unanalysed control flow leave the question open.
"""
import ast
from collections import defaultdict
import posixpath

from .expressions import Unknown, js_integer, literal, python_return
from .tree_sitter_context import _language, _JAVASCRIPT


def _resolve(importer, name, level, sources):
    directory = posixpath.dirname(importer).split("/") if "/" in importer else []
    if level > len(directory) + 1:
        return None
    parts = directory[:len(directory) + 1 - level] if level else []
    module = "/".join(parts + name.split("."))
    possible = [p for p in (module+".py", module+"/__init__.py") if p in sources]
    return possible[0] if len(possible) == 1 else None


def _function_imports(function, imported):
    # A later assignment makes a name local throughout a Python function.
    hidden = set()
    for node in ast.walk(function):
        if isinstance(node, (ast.Yield, ast.YieldFrom, ast.Global, ast.Nonlocal, ast.Import, ast.ImportFrom)):
            return {}
        if isinstance(node, ast.arg):
            hidden.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            hidden.add(node.id)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            hidden.add(node.name)
    return {name: ref for name, ref in imported.items() if name not in hidden}


def _binding(node, imported):
    if not isinstance(node, ast.Call) or node.keywords:
        return None
    callee = node.func
    if isinstance(callee, ast.Name):
        ref = imported.get(callee.id)
        if ref and ref[1] and ref[2] < node.lineno:
            return ref
    if isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
        ref = imported.get(callee.value.id)
        if ref and ref[1] is None and ref[2] < node.lineno:
            return ref[0], callee.attr, ref[2]
    return None


def _calls(path, statements, imported, env, *, test=False, blocker=None, depth=0):
    if depth > 8:
        return
    # Traverse statements in execution order. Stop once local values might have changed.
    for statement in statements:
        try:
            if isinstance(statement, ast.If):
                taken = bool(literal(statement.test, env))
                for value, branch in ((True, statement.body), (False, statement.orelse)):
                    guard = blocker
                    if taken != value:
                        guard = {"path": path, "line": statement.lineno, "taken": taken}
                    yield from _calls(path, branch, imported.copy(), env.copy(), test=test,
                                      blocker=guard, depth=depth+1)
                return
            if isinstance(statement, ast.FunctionDef):
                if (not depth and not statement.decorator_list and statement.name.startswith("test_")
                        and not (statement.args.args or statement.args.kwonlyargs or statement.args.posonlyargs)
                        and (posixpath.basename(path).startswith("test_") or path.endswith("_test.py"))):
                    scope = _function_imports(statement, imported)
                    yield from _calls(path, statement.body, scope, env.copy(), test=True, depth=1)
                imported.pop(statement.name, None)
                continue
            if isinstance(statement, (ast.ImportFrom, ast.Import)):
                if depth:
                    return
                continue
            expected = {}
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                target = statement.targets[0]
                if not isinstance(target, ast.Name):
                    return
                node = statement.value
                if not isinstance(node, ast.Call):
                    env[target.id] = literal(node, env)
                    imported.pop(target.id, None)
                    continue
            elif isinstance(statement, ast.Assert):
                expression = statement.test
                if (not isinstance(expression, ast.Compare) or len(expression.ops) != 1
                        or not isinstance(expression.ops[0], ast.Eq)):
                    return
                expected = {"expected": literal(expression.comparators[0], env)}
                node = expression.left
            elif isinstance(statement, ast.Expr):
                if isinstance(statement.value, ast.Constant):
                    continue
                node = statement.value
            else:
                return
            ref = _binding(node, imported)
            if not ref:
                return
            source, symbol, imported_at = ref
            yield source, symbol, {
                "path": path, "line": node.lineno, "args": [literal(arg, env) for arg in node.args],
                "test": test or bool(expected), "blocker": blocker, "import_line": imported_at, **expected,
            }
            # Do not assume arbitrary effects from a previous call have not changed state.
            return
        except (Unknown, TypeError, IndexError):
            return


def _python(path, text, sources, definitions, forwarders):
    tree = ast.parse(text, filename=path)
    imported = {}
    bound = {fn.name for fn in tree.body if isinstance(fn, ast.FunctionDef)}
    # Refuse to resolve an exported name if another module-level binding could replace it.
    rebound = set()
    for top in tree.body:
        if isinstance(top, ast.FunctionDef):
            continue
        if isinstance(top, (ast.AsyncFunctionDef, ast.ClassDef)):
            rebound.add(top.name)
            bound.add(top.name)
        elif isinstance(top, (ast.ImportFrom, ast.Import)):
            rebound.update(alias.asname or alias.name.split(".")[0] for alias in top.names)
        else:
            writes = {n.id for n in ast.walk(top) if isinstance(n, ast.Name)
                      and isinstance(n.ctx, (ast.Store, ast.Del))}
            bound.update(writes)
            rebound.update(writes)
    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef) and statement.name not in rebound and "*" not in rebound:
            definitions[path, statement.name].append((statement.lineno, statement.end_lineno, statement))
        if not isinstance(statement, (ast.ImportFrom, ast.Import)):
            continue
        for alias in statement.names:
            if alias.name == "*":
                return
            if isinstance(statement, ast.Import):
                name = alias.asname or alias.name.split(".")[0]
                target = _resolve(path, alias.name, 0, sources) if alias.asname or "." not in alias.name else None
                symbol = None
            else:
                name = alias.asname or alias.name
                target = _resolve(path, statement.module or alias.name, statement.level, sources)
                symbol = alias.name if statement.module else None
            if not target or name in bound:
                imported.pop(name, None)
            else:
                imported[name] = (target, symbol, statement.lineno)
            bound.add(name)
    if not imported:
        return
    yield from _calls(path, tree.body, imported.copy(), {})
    # Index only transparent return calls. Evaluate arguments and branch choices
    # later, when a changed definition actually needs its upstream caller.
    if any(not isinstance(top, (ast.Import, ast.ImportFrom, ast.FunctionDef))
           and not (isinstance(top, ast.Expr) and isinstance(top.value, ast.Constant))
           for top in tree.body):
        return
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name in rebound:
            continue
        scope = _function_imports(fn, imported)
        for node in ast.walk(fn):
            if isinstance(node, ast.Return) and (ref := _binding(node.value, scope)):
                source, name, line = ref
                forwarders[source, name].append(((path, fn.name), node.value, line))


def _javascript(path, text, sources, definitions):
    from tree_sitter import Parser

    root = Parser(_language(*_JAVASCRIPT)).parse(text.encode()).root_node
    if root.has_error:
        raise SyntaxError
    bindings = {}
    assertion = None
    for node in root.named_children:
        if node.type == "comment":
            continue
        if node.type == "export_statement":
            function = node.child_by_field_name("declaration")
            if function and function.type == "function_declaration" and not node.text.startswith(b"export default"):
                name = function.child_by_field_name("name").text.decode()
                definitions[path, name].append((function.start_point.row+1, function.end_point.row+1, function))
            continue
        if node.type == "import_statement":
            module = node.child_by_field_name("source").text[1:-1].decode()
            clause = node.named_children[0]
            if clause.type != "import_clause" or len(clause.named_children) != 1:
                continue
            names = clause.named_children[0]
            if module == "node:assert/strict" and names.type == "identifier":
                assertion = names.text
            if names.type == "named_imports" and module.startswith(("./", "../")):
                target = posixpath.normpath(posixpath.join(posixpath.dirname(path), module))
                if target not in sources:
                    continue
                for item in names.named_children:
                    if item.type != "import_specifier":
                        continue
                    name = item.child_by_field_name("name")
                    local = (item.child_by_field_name("alias") or name).text
                    if local in bindings:
                        return
                    bindings[local] = (target, name.text.decode(), node.start_point.row+1)
            continue
        if node.type != "expression_statement" or not assertion:
            return
        call = node.named_children[0]
        if call.type != "call_expression" or call.child_by_field_name("function").text != assertion+b".equal":
            return
        args = call.child_by_field_name("arguments").named_children
        if len(args) != 2 or args[0].type != "call_expression":
            return
        actual, expected = args
        callee = actual.child_by_field_name("function").text
        if callee not in bindings:
            return
        source, symbol, line = bindings[callee]
        try:
            yield source, symbol, {
                "path": path, "line": actual.start_point.row+1, "test": True, "blocker": None,
                "import_line": line, "expected": js_integer(expected),
                "args": [js_integer(x) for x in actual.child_by_field_name("arguments").named_children],
            }
        except Unknown:
            return
        return


class SourceQueries:
    """Per-snapshot index. Cache only resolved source facts, never a candidate's verdict."""

    EXPECTED = {
        "definition": "unique declaration enclosing the change",
        "callers": "resolved import and an observed call with known arguments",
        "forward": "unchanged function returning a resolved call on the observed path",
        "tests": "an independent assertion about the returned value",
    }

    def __init__(self, sources, limit=64):
        self.log = []
        self.gaps = set()
        self.cache = {}
        self.limit = limit
        self.definitions = defaultdict(list)
        self.calls = defaultdict(list)
        self.forwarders = defaultdict(list)
        if not limit:
            self.gaps.add("query-budget")
            return
        for path, source in sources.items():
            try:
                if path.endswith(".py"):
                    calls = _python(path, source, sources, self.definitions, self.forwarders)
                elif path.endswith((".js", ".mjs")):
                    calls = _javascript(path, source, sources, self.definitions)
                else:
                    continue
                for target, name, call in calls:
                    self.calls[target, name].append(call)
            except (SyntaxError, RecursionError, ValueError, ImportError):
                self.gaps.add("unparsed-source")

    def _forwarded(self, candidate, target, trail=()):
        """Each hop requires a unique declaration and the actual selected return."""
        for wrapper, call, line in self.forwarders.get(target, ()):
            path, name = wrapper
            if path in trail or path == target[0] or len(trail) >= 4:
                self.gaps.add("call-chain-limit")
                continue
            scope = self.lookup(candidate, path, name, "forward", trail=(*trail, target[0]))
            if scope["status"] == "exhausted":
                return
            if scope["status"] != "found":
                continue
            function = self.definitions[wrapper][0][2]
            for root in scope["items"]:
                if root.get("blocker") or root["path"] in (*trail, path, target[0]):
                    continue
                try:
                    expression, env, outcome = python_return(function, root["args"])
                    if expression is not call:
                        continue
                    args = [literal(arg, env) for arg in call.args]
                except (Unknown, IndexError, TypeError, RecursionError):
                    continue
                hop = {"path": path, "symbol": name, "line": call.lineno, "import_line": line,
                       "branches": outcome["branches"], "args": args}
                yield {**root, "entry_args": root.get("entry_args", root["args"]),
                       "args": args, "via": [*root.get("via", ()), hop]}

    def lookup(self, candidate, path, symbol, operation, *, trail=()):
        # A forwarding result is valid only for the same remaining depth and exclusions.
        key = path, symbol, operation, trail
        cached = key in self.cache
        if cached:
            result = self.cache[key]
        elif len(self.cache) >= self.limit:
            self.gaps.add("query-budget")
            result = {"status": "exhausted", "items": []}
        else:
            # Reserve the slot before following a reference, including cycles.
            self.cache[key] = {"status": "missing", "items": []}
            definitions = self.definitions.get((path, symbol), [])
            status = "ambiguous" if len(definitions) > 1 else "missing"
            items = []
            if len(definitions) == 1:
                if operation == "definition":
                    first, last, _ = definitions[0]
                    items = [{"path": path, "line": first, "end": last}]
                else:
                    items = [c for c in self.calls.get((path, symbol), ())
                             if operation != "tests" or c["test"]]
                    if operation != "tests":
                        for linked in self._forwarded(candidate, (path, symbol), trail):
                            if len(items) >= 128:
                                self.gaps.add("decision-limit")
                                break
                            items.append(linked)
                if items:
                    status = "found"
            result = {"status": status, "items": items}
            self.cache[key] = result
        self.log.append({"candidate": candidate, "operation": operation,
                         "expected": self.EXPECTED[operation], "path": path,
                         "symbol": symbol, "status": result["status"], "cached": cached})
        return result
