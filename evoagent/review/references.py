"""Resolve direct and forwarded calls in an immutable source snapshot.

Only import targets that exist in the supplied snapshot may create an edge.
Dynamic dispatch, shadowing and unanalysed control flow leave the question open.
"""
import ast
from collections import defaultdict
import posixpath

from .expressions import Projection, Unknown, literal, projected, python_parameters
from .script_calls import SCRIPT_EXTENSIONS, script_calls


def _resolve(importer, name, level, sources):
    directory = posixpath.dirname(importer).split("/") if "/" in importer else []
    if level > len(directory):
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


def _reference(node, imported):
    """Return the stable import behind a name, module attribute or local alias."""
    if isinstance(node, ast.Name):
        ref = imported.get(node.id)
        if ref and ref[2] < node.lineno:
            return ref
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        ref = imported.get(node.value.id)
        if ref and ref[1] is None and ref[2] < node.lineno:
            return ref[0], node.attr, ref[2]
    return None


def _assignment(node):
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
    elif (isinstance(node, ast.AnnAssign) and node.value is not None
          and isinstance(node.annotation, ast.Name) and node.annotation.id in {"int", "str", "bool"}):
        target = node.target
    else:
        return None
    return target.id if isinstance(target, ast.Name) else None


def _bind_import(statement, imported, *namespaces):
    # A later import may replace an alias created by an ordinary assignment.
    for alias in statement.names:
        name = alias.asname or alias.name.split(".")[0]
        if name in imported and imported[name][2] != statement.lineno:
            del imported[name]
        for namespace in namespaces:
            namespace.pop(name, None)


def _calls(path, statements, imported, env, *, test=False, blocker=None, wrapper=False):
    """Follow a single effect-free path from the first call to a return or assertion.

    The projection is symbolic until both versions of the changed function have
    been interpreted. A second call or a branch on that unknown value stops it.
    """
    observed = None
    branches = []
    tests = {}

    def observe(node):
        nonlocal observed
        ref = _reference(node.func, imported)
        if observed or not ref or not ref[1] or node.keywords:
            raise Unknown
        source, symbol, imported_at = ref
        observed = source, symbol, {
            "path": path, "line": node.lineno, "args": [literal(arg, env) for arg in node.args],
            "test": test, "blocker": blocker, "import_line": imported_at,
        }

    def finish(value, **details):
        source, symbol, call = observed
        if value.steps:
            call["flow"] = [dict(step, path=path) for step in value.steps]
        return source, symbol, {**call, **details}

    remaining = list(reversed(statements))
    try:
        while remaining:
            statement = remaining.pop()
            if isinstance(statement, ast.If):
                taken = bool(literal(statement.test, env))
                guard = {"path": path, "line": statement.lineno, "taken": taken}
                branches.append({"line": statement.lineno, "taken": taken})
                if len(branches) > 8:
                    raise Unknown
                if not (wrapper or observed or blocker):
                    # A statically skipped call is useful counterevidence, never a live value.
                    skipped = statement.orelse if taken else statement.body
                    yield from _calls(path, skipped, imported.copy(), env.copy(), test=test, blocker=guard)
                remaining.extend(reversed(statement.body if taken else statement.orelse))
                continue
            if isinstance(statement, ast.FunctionDef):
                if wrapper or test or branches or observed or blocker:
                    raise Unknown
                tests.pop(statement.name, None)
                if (not statement.decorator_list and statement.name.startswith("test_")
                        and not (statement.args.args or statement.args.kwonlyargs or statement.args.posonlyargs
                                 or statement.args.vararg or statement.args.kwarg)
                        and (posixpath.basename(path).startswith("test_") or path.endswith("_test.py"))):
                    tests[statement.name] = statement
                imported.pop(statement.name, None)
                env.pop(statement.name, None)
                continue
            if isinstance(statement, (ast.ImportFrom, ast.Import)):
                if wrapper or test or branches or observed:
                    raise Unknown
                _bind_import(statement, imported, tests, env)
                continue
            if target := _assignment(statement):
                tests.pop(target, None)
                ref = _reference(statement.value, imported)
                if ref:
                    imported[target] = ref
                    env.pop(target, None)
                else:
                    env[target] = projected(statement.value, env, observe)
                    imported.pop(target, None)
                continue
            if wrapper and isinstance(statement, ast.Return):
                value = projected(statement.value, env, observe)
                if isinstance(value, Projection):
                    yield finish(value, branches=branches, return_line=statement.lineno)
                return
            if not wrapper and isinstance(statement, ast.Assert):
                check = statement.test
                if not (isinstance(check, ast.Compare) and len(check.ops) == 1
                        and isinstance(check.ops[0], ast.Eq)):
                    raise Unknown
                left = projected(check.left, env, observe)
                right = projected(check.comparators[0], env, observe)
                if isinstance(right, Projection):
                    left, right = right, left
                if isinstance(left, Projection) and not isinstance(right, Projection):
                    consumer = {"path": path, "line": statement.lineno, "kind": "assert"}
                    yield finish(left, expected=right, test=True, consumer=consumer)
                    return
                break
            if isinstance(statement, ast.Expr):
                if isinstance(statement.value, ast.Constant):
                    continue
                if not wrapper and isinstance(statement.value, ast.Call):
                    observe(statement.value)
                    break
            raise Unknown
        else:
            # Tests run after module initialization, not at their declaration.
            # Never use stale globals or collect tests after an unknown effect.
            if not observed:
                for function in tests.values():
                    scope = _function_imports(function, imported)
                    values = _function_imports(function, env)
                    yield from _calls(path, function.body, scope, values, test=True)
    except (Unknown, TypeError, IndexError):
        pass
    # A reached call can still witness a new exception. A wrapper must prove
    # that its result reaches the caller before inheriting the caller's assertion.
    if observed and not wrapper:
        yield observed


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
    # Keep only modules whose aliases can be resolved without running initializers.
    # These are possible edges; only the selected return path can prove a hop.
    for top in tree.body:
        if isinstance(top, (ast.Import, ast.ImportFrom)):
            _bind_import(top, imported)
            continue
        if isinstance(top, ast.FunctionDef):
            imported.pop(top.name, None)
            continue
        if isinstance(top, ast.Expr) and isinstance(top.value, ast.Constant):
            continue
        target = _assignment(top)
        if not target or target in imported or not (ref := _reference(top.value, imported)):
            return
        imported[target] = ref
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name in rebound:
            continue
        if not any(isinstance(node, ast.Return) and node.value for node in ast.walk(fn)):
            continue
        scope = _function_imports(fn, imported)
        possible = scope.copy()
        seen = set()
        for node in ast.walk(fn):
            if (target := _assignment(node)) and (alias := _reference(node.value, possible)):
                possible[target] = alias
            ref = _reference(node, possible)
            if ref and ref[1] and ref[:2] not in seen:
                seen.add(ref[:2])
                forwarders[ref[:2]].append(((path, fn.name), scope))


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
                elif path.endswith(SCRIPT_EXTENSIONS):
                    calls = script_calls(path, source, sources, self.definitions, self.gaps)
                else:
                    continue
                for target, name, call in calls:
                    self.calls[target, name].append(call)
            except (SyntaxError, RecursionError, ValueError, ImportError):
                self.gaps.add("unparsed-source")

    def _forwarded(self, candidate, target, trail=()):
        """Each hop requires a unique declaration and the actual selected return."""
        for wrapper, imports in self.forwarders.get(target, ()):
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
                    env = python_parameters(function, root["args"])
                    reached = next(_calls(path, function.body, imports.copy(), env, wrapper=True), None)
                    if not reached or reached[:2] != target:
                        continue
                except (Unknown, IndexError, TypeError, RecursionError):
                    continue
                call = reached[2]
                hop = {key: call[key] for key in ("path", "line", "import_line", "branches", "args", "return_line")}
                hop["symbol"] = name
                linked = {**root, "entry_args": root.get("entry_args", root["args"]),
                          "args": call["args"], "via": [*root.get("via", ()), hop]}
                if call.get("flow"):
                    # Invocation travels inward while values flow back out.
                    linked["flow"] = [*call["flow"], *root.get("flow", ())]
                yield linked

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
