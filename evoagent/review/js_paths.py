"""Directed JS/TS witnesses from the existing tree-sitter parse and lexical bindings."""

from collections import defaultdict


def _parameters(scope):
    single = scope.child_by_field_name("parameter")
    if single:
        return [single.text] if single.type == "identifier" else None
    params = scope.child_by_field_name("parameters")
    if not params:
        return None
    names = []
    for param in params.named_children:
        if param.type == "comment":
            continue
        name = param.child_by_field_name("pattern") or param
        if name.type != "identifier" or name.text in names:
            return None
        names.append(name.text)
    return names


def _declaration(call):
    """Only direct captures of this call may link to a const's consumers."""
    parent = call.parent
    while parent.type in {"parenthesized_expression", "await_expression", "as_expression", "non_null_expression"}:
        parent = parent.parent
    if parent.type == "variable_declarator":
        name = parent.child_by_field_name("name")
        if name.type == "identifier":
            return name.text.decode(), parent.start_point.row + 1


class JavaScriptPaths:
    def __init__(self, graph):
        self.graph = graph
        self.functions = defaultdict(list)
        self.calls = []

    def scope(self, path, scope, reads, const, written, calls):
        graph = self.graph

        def at(node):
            return path, node.start_point.row + 1

        body = scope if scope.type == "program" else scope.child_by_field_name("body")
        if body is None:
            return
        header = at(scope)
        params = _parameters(scope)
        exits = []
        dead = set()

        def exclude(node, terminal):
            if node is None:
                return
            dead.update((path, i) for i in range(at(node)[1], node.end_point.row + 2))
            graph.fact([at(node)], at(node), "unreachable after", terminal)

        def walk(node, guards=(), depth=0):
            """Return the terminating site only when every branch exits."""
            if node is None or depth > 64:
                return None
            site = at(node)
            if node.type in {"program", "statement_block", "else_clause", "if_statement"}:
                terminal = None
                for stmt in ([node] if node.type == "if_statement" else node.named_children):
                    if stmt.type in {"comment", "import_statement"}:
                        continue
                    if terminal:
                        exclude(stmt, terminal)
                        continue
                    if stmt.type != "if_statement":
                        terminal = walk(stmt, guards, depth + 1)
                        continue

                    guard = at(stmt)
                    for condition in guards:
                        graph.fact([guard], *condition, guard)
                    yes = stmt.child_by_field_name("consequence")
                    no = stmt.child_by_field_name("alternative")
                    condition = stmt.child_by_field_name("condition")
                    while condition.type == "parenthesized_expression" and condition.named_child_count == 1:
                        condition = condition.named_children[0]
                    if condition.type in {"true", "false"}:
                        live, skipped = (yes, no) if condition.type == "true" else (no, yes)
                        exclude(skipped, guard)
                        terminal = walk(live, guards, depth + 1)
                        continue
                    positive = walk(yes, (*guards[-2:], (guard, "true ->")), depth + 1)
                    negative = walk(no, (*guards[-2:], (guard, "false ->")), depth + 1) if no else None
                    if positive and negative:
                        terminal = guard
                    elif positive or negative:
                        truth = "false" if positive else "true"
                        guards = (*guards[-2:], (guard, truth + " required, other path exits at",
                                                 positive or negative, "before"))
                return terminal

            for condition in guards:
                graph.fact([site, condition[0]], *condition, site)
            if node.type in {"return_statement", "throw_statement"}:
                exits.append((site, node.type == "throw_statement"))
                return site
            if node.type in {"break_statement", "continue_statement"}:
                return site
            if node.type == "try_statement":
                before = len(exits)
                terminal = walk(node.child_by_field_name("body"), guards, depth + 1)
                if handler := node.child_by_field_name("handler"):
                    exits[before:] = [item for item in exits[before:] if not item[1]]
                    caught = walk(handler.child_by_field_name("body"),
                                  (*guards[-2:], (at(handler), "on exception ->")), depth + 1)
                    terminal = terminal and caught
                if final := node.child_by_field_name("finalizer"):
                    pending = len(exits)
                    override = walk(final.child_by_field_name("body"),
                                    (*guards[-2:], (at(final), "finally ->")), depth + 1)
                    if override:
                        del exits[before:pending]
                        terminal = override
                return terminal
            if node.type in {"for_statement", "for_in_statement", "while_statement", "do_statement"}:
                walk(node.child_by_field_name("body"), (*guards[-2:], (site, "per iteration ->")), depth + 1)
            return None

        if body.type in {"statement_block", "program"}:
            walk(body)
        elif scope.type == "arrow_function":
            exits.append((at(body), False))
        if scope.type != "program":
            self.functions[header].append((params, exits, any(c.type == "async" for c in scope.children)))

        for name, site in reads:
            if site in dead or name in written:
                continue
            if name in const:
                origin = const[name]
                if not origin or at(origin) in dead or at(origin)[1] >= site[1]:
                    continue
                block = origin.parent.parent
                if block.type == "statement_block" and site[1] > block.end_point.row + 1:
                    continue
                source = at(origin)
            elif params and name in params and site[1] > header[1]:
                source = header
            else:
                continue
            label = name.decode()
            if len(graph.inputs[site]) < 16:
                graph.inputs[site].append((source, label))
            if len(graph.uses[source]) < 16:
                graph.uses[source].append((site, label))

        for site, target, item in calls:
            if site in dead:
                continue
            arguments = item.child_by_field_name("arguments")
            if not arguments or arguments.type != "arguments":
                continue
            args = [arg for arg in arguments.named_children if arg.type != "comment"]
            if any(arg.type == "spread_element" for arg in args) or len(args) > 12:
                continue
            actuals = [(arg.text.decode()[:80], at(arg)) for arg in args]
            self.calls.append((site, target, actuals, _declaration(item), item.parent.type == "await_expression"))

    def resolve(self, exports):
        graph = self.graph
        for site, target, actuals, capture, awaited in self.calls:
            candidates = exports.get(target, ())
            if len(candidates) != 1:
                continue
            header = candidates[0]
            signatures = self.functions.get(header, ())
            if len(signatures) != 1:
                continue
            params, exits, asynchronous = signatures[0]
            if params is None or len(params) != len(actuals) or asynchronous and not awaited:
                continue
            bound = {name.decode(): arg for name, arg in zip(params, actuals)}
            binding = ", ".join(f"{arg} -> {param}" for param, (arg, _) in bound.items())
            graph.fact([site], site, f"calls ({binding})", header)
            graph.fact([header], site, f"calls ({binding})", header, anchor_only=True)
            declaration = (site[0], capture[1]) if capture else site
            if declaration != site and len(graph.inputs[declaration]) < 16:
                graph.inputs[declaration].append((site, capture[0]))
            for use, param in graph.uses.get(header, ()):
                if param not in bound:
                    continue
                actual, argument_site = bound[param]
                for source, variable in graph.inputs.get(argument_site, ()):
                    if actual == variable:
                        graph.fact([source, use], source, "via", site, f"{variable} -> {param} at", use,
                                   anchor_only=True)
            for origin, thrown in exits[:8]:
                parts = (origin, "may throw at" if thrown else "returns to", site)
                graph.fact([site], *parts)
                graph.fact([origin], *parts, anchor_only=True)
                if len(graph.results[site]) < 8:
                    graph.results[site].append(origin)
                if capture and not thrown:
                    for use, name in graph.uses.get(declaration, ()):
                        if name == capture[0]:
                            graph.fact([origin], *parts, f"via {name} ->", use, anchor_only=True)
