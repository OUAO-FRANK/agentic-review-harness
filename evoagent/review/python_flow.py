"""Bounded Python may-flow witnesses over a parsed snapshot; no code execution."""

import ast
from collections import defaultdict, deque


def _bind(call, args):
    """Only bind calls whose arguments have a single unambiguous destination."""
    positional = [a.arg for a in args.posonlyargs + args.args]
    keywords = {a.arg for a in args.args + args.kwonlyargs}
    required = set(positional[:len(positional) - len(args.defaults)])
    required.update(a.arg for a, default in zip(args.kwonlyargs, args.kw_defaults) if default is None)
    if len(call.args) > len(positional) or any(isinstance(a, ast.Starred) for a in call.args):
        return None
    bound = dict(zip(positional, call.args))
    for item in call.keywords:
        if item.arg not in keywords or item.arg in bound:
            return None
        bound[item.arg] = item.value
    if required <= bound.keys():
        return bound


def _join(*states):
    """Join only live predecessors. Keep up to four definitions per variable."""
    result = None
    for state in states:
        if state is None:
            continue
        if result is None:
            result = state.copy()
        else:
            for name, origins in state.items():
                result[name] = tuple(dict.fromkeys(origins + result.get(name, ())))[:4]
    return result


def _handler(kind, handlers):
    for handler in handlers:
        if handler.type is None:
            return handler
        names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        if any(isinstance(t, ast.Name) and t.id in (kind, "Exception", "BaseException") for t in names):
            return handler


def _expr(node):
    try:
        return ast.unparse(node)[:80]
    except (RecursionError, ValueError):
        return "…"


def _empty_loop(stmt):
    if isinstance(stmt, ast.While):
        return isinstance(stmt.test, ast.Constant) and not stmt.test.value
    seq = stmt.iter
    return (isinstance(seq, (ast.Tuple, ast.List, ast.Set)) and not seq.elts
            or isinstance(seq, ast.Dict) and not seq.keys
            or isinstance(seq, ast.Constant) and seq.value in ("", b""))


class PythonPaths:
    def __init__(self):
        self.facts = defaultdict(list)
        self.anchor_facts = defaultdict(list)
        self.results = defaultdict(list)
        self.inputs = defaultdict(list)
        self.uses = defaultdict(list)
        self.functions = {}
        self.generators = set()
        self.exits = defaultdict(list)
        self.calls = []

    def fact(self, sites, *parts, anchor_only=False):
        table = self.anchor_facts if anchor_only else self.facts
        for site in sites:
            if len(table[site]) < 16:
                table[site].append(parts)

    def scope(self, path, node, args, expressions, target):
        header = None if isinstance(node, ast.Module) else (path, node.lineno)
        if header:
            self.functions[header] = node

        def at(stmt):
            return path, stmt.lineno

        def block(body, values, guards=(), handlers=(), cleanup=(), loop=None):
            for stmt in body:
                site = at(stmt)
                if values is None:
                    self.fact([site], site, "unreachable after unconditional exit")
                    continue
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                for guard in guards[-4:]:
                    self.fact([site, guard[0]], *guard, site)

                stores, awaited = set(), set()
                for item in expressions(stmt):
                    if isinstance(item, ast.Name):
                        if isinstance(item.ctx, ast.Store):
                            stores.add(item.id)
                            if not isinstance(stmt, ast.AugAssign):
                                continue
                        for source in values.get(item.id, ()):
                            if source == site or len(self.inputs[site]) >= 16:
                                continue
                            self.inputs[site].append((source, item.id))
                            if len(self.uses[source]) < 16:
                                self.uses[source].append((site, item.id))
                    elif isinstance(item, (ast.Yield, ast.YieldFrom)):
                        self.generators.add(header)
                    elif isinstance(item, ast.Await):
                        awaited.add(item.value)
                    elif isinstance(item, ast.Call):
                        if ref := target(item.func):
                            self.calls.append((site, ref[0], item, item in awaited, handlers, cleanup))
                        if isinstance(item.func, ast.Attribute) and isinstance(item.func.value, ast.Name):
                            name = item.func.value.id
                            if item.func.attr in {"append", "extend", "add", "update", "insert"} and name in values:
                                stores.add(name)
                        if handlers:
                            for handler in handlers[:3]:
                                self.fact([site], site, "on matching exception ->", at(handler),
                                          "handler ->", at(handler.body[0]))
                        if cleanup:
                            self.fact([site], site, "finally ->", cleanup[0])

                if isinstance(stmt, ast.If):
                    branches = []
                    for truth, branch in ((True, stmt.body), (False, stmt.orelse)):
                        if isinstance(stmt.test, ast.Constant) and bool(stmt.test.value) != truth:
                            branches.append(block(branch, None))
                            continue
                        branch_guard = (site, "true ->" if truth else "false ->")
                        branches.append(block(branch, values.copy(), guards + (branch_guard,), handlers, cleanup, loop))
                    values = _join(*branches)
                    if values is not None and None in branches and not isinstance(stmt.test, ast.Constant):
                        skipped = stmt.body if branches[0] is None else stmt.orelse
                        live = "false" if branches[0] is None else "true"
                        if isinstance(skipped[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                            guard = (site, live + " required, opposite path exits at", at(skipped[-1]), "before")
                        else:
                            guard = (site, live + " required, opposite branch exits before")
                        guards = (*guards[-3:], guard)
                elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                    iteration = values.copy()
                    for name in stores:
                        iteration[name] = (site,)
                    breaks, continues = [], []
                    if _empty_loop(stmt):
                        iteration = None
                    end = block(stmt.body, iteration, guards + ((site, "per iteration ->"),),
                                handlers, cleanup, (breaks, continues))
                    carried = _join(end, *continues)
                    for name, definitions in (carried or {}).items():
                        if name in stores or definitions == values.get(name):
                            continue
                        for initial in values.get(name, ()):
                            for read, variable in self.uses.get(initial, ()):
                                if variable == name and site[1] < read[1] <= stmt.body[-1].end_lineno:
                                    for origin in definitions:
                                        if origin not in values[name]:
                                            self.fact([origin, read], origin, "next iteration via", site,
                                                      f"{name} ->", read)
                    exhausted = _join(values, carried)
                    if isinstance(stmt, ast.While) and isinstance(stmt.test, ast.Constant) and stmt.test.value:
                        exhausted = None
                    exhausted = block(stmt.orelse, exhausted, guards + ((site, "exhausted ->"),),
                                      handlers, cleanup, loop)
                    values = _join(exhausted, *breaks)
                elif isinstance(stmt, (ast.Try, ast.TryStar)):
                    previous = len(self.exits[header])
                    final = (at(stmt.finalbody[0]),) if stmt.finalbody else ()
                    inner = final + cleanup
                    normal = block(stmt.body, values.copy(), guards, tuple(stmt.handlers) + handlers, inner, loop)
                    normal = block(stmt.orelse, normal, guards, handlers, inner, loop)
                    fallbacks = [block(h.body, values.copy(), guards + ((at(h), "handler ->"),),
                                       handlers, inner, loop) for h in stmt.handlers]
                    merged = _join(normal, *fallbacks)
                    if final:
                        pending = len(self.exits[header])
                        end = block(stmt.finalbody, merged if merged is not None else values,
                                    guards + ((site, "finally ->"),), handlers, cleanup, loop)
                        if end is None:
                            # A terminating finally overrides pending returns and raises.
                            del self.exits[header][previous:pending]
                        merged = end if merged is not None else None
                    values = merged
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    values = block(stmt.body, values, guards + ((site, "inside ->"),), handlers, cleanup, loop)
                elif isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                    if cleanup:
                        self.fact([site], site, "finally ->", cleanup[0])
                    if isinstance(stmt, ast.Return):
                        self.exits[header].append((site, None))
                    elif isinstance(stmt, ast.Raise):
                        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
                        kind = exc.id if isinstance(exc, ast.Name) else "unknown"
                        if caught := _handler(kind, handlers):
                            self.fact([site], site, "caught by", at(caught), "->", at(caught.body[0]))
                        elif not handlers:
                            self.exits[header].append((site, kind))
                    elif loop is not None:
                        loop[isinstance(stmt, ast.Continue)].append(values)
                    values = None
                else:
                    for name in stores:
                        values[name] = (site,)
            return values

        block(node.body, {name: (header,) for name in args})

    def resolve(self, definitions):
        for site, name, call, awaited, handlers, cleanup in self.calls:
            candidates = definitions.get(name, ())
            if len(candidates) != 1:
                continue
            header = candidates[0]
            fn = self.functions.get(header)
            if fn is None or fn.decorator_list or header in self.generators:
                continue
            if isinstance(fn, ast.AsyncFunctionDef) and not awaited:
                continue
            if (bound := _bind(call, fn.args)) is None:
                continue
            binding = ", ".join(f"{_expr(value)} -> {key}" for key, value in list(bound.items())[:6])
            self.fact([site], site, f"calls ({binding})", header)
            self.fact([header], site, f"calls ({binding})", header, anchor_only=True)
            for use, param in self.uses.get(header, ()):
                actual = bound.get(param)
                if not isinstance(actual, ast.Name):
                    continue
                for source, variable in self.inputs.get(site, ()):
                    if variable == actual.id:
                        self.fact([source, use], source, "via", site, f"{variable} -> {param} at", use,
                                  anchor_only=True)
            for origin, kind in self.exits[header][:8]:
                if kind:
                    parts = [origin, "may raise at", site]
                    if caught := _handler(kind, handlers):
                        parts += ["caught by", (site[0], caught.lineno), "->", (site[0], caught.body[0].lineno)]
                    if cleanup:
                        parts += ["finally ->", cleanup[0]]
                else:
                    parts = [origin, "returns to", site]
                self.fact([site], *parts)
                self.fact([origin], *parts, anchor_only=True)
                if len(self.results[site]) < 8:
                    self.results[site].append(origin)
                if not kind:
                    for use, variable in self.uses.get(site, ())[:3]:
                        self.fact([origin], *parts, f"via {variable} ->", use, anchor_only=True)
        self.functions.clear()
        self.generators.clear()
        self.exits.clear()
        self.calls.clear()

    def witnesses(self, start):
        """Traverse return origins without crossing into a sibling caller."""
        queue = deque([start])
        seen = {start}
        while queue:
            site = queue.popleft()
            yield from self.facts.get(site, ())
            if site == start:
                yield from self.anchor_facts.get(site, ())
            for source in self.results.get(site, ()):
                if source not in seen and len(seen) < 16:
                    seen.add(source)
                    queue.append(source)
            for source, name in self.inputs.get(site, ()):
                yield source, f"via {name} ->", site
                if source not in seen and len(seen) < 16:
                    seen.add(source)
                    queue.append(source)
            if site == start:
                for use, name in self.uses.get(site, ()):
                    yield site, f"via {name} ->", use

    def render(self, lines, start, limit):
        def label(part):
            if isinstance(part, str):
                return part
            path, number = part
            return f"{path}:{number} {lines[path][number - 1].strip()[:128]}"

        rows = {}
        for parts in self.witnesses(start):
            row = " ".join(map(label, parts))
            if row not in rows and len(row) <= limit:
                rows[row] = None
                limit -= len(row) + 1
            if limit <= 0:
                break
        return "\n".join(rows)
