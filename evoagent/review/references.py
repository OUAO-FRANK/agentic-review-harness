"""Resolve supported, unambiguous calls across two local source files.

Only import targets that exist in the supplied snapshot may create an edge.
Dynamic dispatch, shadowing and unanalysed control flow leave the question open.
"""
import ast
from collections import defaultdict
import posixpath

from .expressions import Unknown, js_integer, literal
from .tree_sitter_context import _language, _JAVASCRIPT


def _resolve(importer, name, level, sources):
    directory = posixpath.dirname(importer).split("/") if "/" in importer else []
    if level > len(directory) + 1:
        return None
    parts = directory[:len(directory) + 1 - level] if level else []
    module = "/".join(parts + name.split("."))
    possible = [p for p in (module+".py", module+"/__init__.py") if p in sources]
    return possible[0] if len(possible) == 1 else None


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
                    yield from _calls(path, statement.body, imported.copy(), env.copy(), test=True, depth=1)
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
            if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name)
                    or node.keywords or node.func.id not in imported):
                return
            source, symbol, imported_at = imported[node.func.id]
            if imported_at >= node.lineno:
                return
            yield source, symbol, {
                "path": path, "line": node.lineno, "args": [literal(arg, env) for arg in node.args],
                "test": test or bool(expected), "blocker": blocker, "import_line": imported_at, **expected,
            }
            # Do not assume arbitrary effects from a previous call have not changed state.
            return
        except (Unknown, TypeError, IndexError):
            return


def _python(path, text, sources, definitions):
    tree = ast.parse(text, filename=path)
    imported = {}
    bound = set()
    # Refuse to resolve an exported name if another module-level binding could replace it.
    rebound = set()
    for top in tree.body:
        if isinstance(top, ast.FunctionDef):
            continue
        if isinstance(top, (ast.AsyncFunctionDef, ast.ClassDef)):
            rebound.add(top.name)
        elif isinstance(top, (ast.ImportFrom, ast.Import)):
            rebound.update(alias.asname or alias.name.split(".")[0] for alias in top.names)
        else:
            rebound.update(n.id for n in ast.walk(top) if isinstance(n, ast.Name)
                           and isinstance(n.ctx, (ast.Store, ast.Del)))
    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef) and statement.name not in rebound and "*" not in rebound:
            definitions[path, statement.name].append((statement.lineno, statement.end_lineno, statement))
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                name = alias.asname or alias.name.split(".")[0]
                bound.add(name)
                imported.pop(name, None)
        if not isinstance(statement, ast.ImportFrom):
            continue
        target = _resolve(path, statement.module or "", statement.level, sources)
        for alias in statement.names:
            name = alias.asname or alias.name
            if name == "*":
                return
            if not target or name in bound:
                imported.pop(name, None)
            else:
                imported[name] = (target, alias.name, statement.lineno)
            bound.add(name)
    if imported:
        yield from _calls(path, tree.body, imported, {})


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
        "tests": "an independent assertion about the returned value",
    }

    def __init__(self, sources, limit=64):
        self.log = []
        self.gaps = set()
        self.cache = {}
        self.limit = limit
        self.definitions = defaultdict(list)
        self.calls = defaultdict(list)
        if not limit:
            self.gaps.add("query-budget")
            return
        for path, source in sources.items():
            if path.endswith(".py"):
                parse = _python
            elif path.endswith((".js", ".mjs")):
                parse = _javascript
            else:
                continue
            try:
                for target, name, call in parse(path, source, sources, self.definitions):
                    self.calls[target, name].append(call)
            except (SyntaxError, RecursionError, ValueError, ImportError):
                self.gaps.add("unparsed-source")

    def lookup(self, candidate, path, symbol, operation):
        key = path, symbol, operation
        cached = key in self.cache
        if cached:
            result = self.cache[key]
        elif len(self.cache) >= self.limit:
            self.gaps.add("query-budget")
            result = {"status": "exhausted", "items": []}
        else:
            definitions = self.definitions.get((path, symbol), [])
            status = "ambiguous" if len(definitions) > 1 else "missing"
            items = []
            if len(definitions) == 1:
                if operation == "definition":
                    first, last, _ = definitions[0]
                    items = [{"path": path, "line": first, "end": last}]
                else:
                    items = [c for c in self.calls.get((path, symbol), ())
                             if operation == "callers" or c["test"]]
                if items:
                    status = "found"
            result = {"status": status, "items": items}
            self.cache[key] = result
        self.log.append({"candidate": candidate, "operation": operation,
                         "expected": self.EXPECTED[operation], "path": path,
                         "symbol": symbol, "status": result["status"], "cached": cached})
        return result
