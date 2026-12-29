"""Small, closed-world witnesses. Never evaluate repository expressions."""

import ast
import json
import re
from collections import defaultdict
from pathlib import PurePosixPath

from .tree_sitter_context import _GRAMMARS, _language


_MECHANISM = {
    "narrowing": "overflow",
    "serial_send": "performance",
    "send_exception": "exception",
    "json_frame": "exception",
    "json_shape": "exception",
    "socket_state": "ordering",
    "empty_option": "overwrite",
}


def _proof(kind, lines, fact, title, trigger, effect, test, fix):
    return dict(kind=kind, lines=lines, fact=fact,
                scenario=dict(title=title, mechanism=_MECHANISM[kind], trigger=trigger, effect=effect,
                              test=test, fix=fix))


def _rust_code(lines):
    """Ignore examples inside block comments and multiline string literals."""
    depth = 0
    quote = None
    for number, line in enumerate(lines, 1):
        if not depth and not quote:
            yield number
        for token in re.finditer(r'//|/\*|\*/|\\.|r#+"|"#*', line):
            text = token[0]
            if quote:
                if text == quote:
                    quote = None
            elif text == "/*":
                depth += 1
            elif depth:
                depth -= int(text == "*/")
            elif text == "//":
                break
            elif text.endswith('"'):
                quote = '"' + text[1:-1]


def _narrowing(lines, changed):
    """Require a typed argument, first-statement cast, then a rejecting upper bound."""
    for i in _rust_code(lines):
        if i not in changed or not 1 < i < len(lines) or len(lines[i-1]) > 300:
            continue
        cast = re.fullmatch(r"let (\w+)\s*=\s*(\w+) as u(8|16|32|64);", lines[i-1].strip())
        if not cast:
            continue
        dest, src, width = cast.groups()
        header = re.fullmatch(r"(?:pub )?fn \w+\(([^()]*)\)[^{]*\{", lines[i-2].strip())
        if not header:
            continue
        arg = re.search(rf"(?:^|,)\s*{src}\s*:\s*u(16|32|64|128)\b", header[1])
        if not arg or int(arg[1]) <= int(width):
            continue
        guard = re.match(rf"if {dest}\s*>=\s*([\w:]+(?:\(\))?)\s*\{{\s*return\b[^{{}}]*;\s*\}}",
                         " ".join(s.strip() for s in lines[i:i+3]))
        if not guard:
            continue
        limit = guard[1]
        value = 1 << int(width)
        if limit.isdecimal() and (len(limit) > 20 or not 0 < int(limit) < value):
            continue
        narrowed = value % (1 << int(width))
        yield _proof(
            "narrowing", [i, i-1, i+1],
            f"{src}={value} fits u{arg[1]}. The u{width} cast gives {dest}={narrowed} before "
            f"the comparison. For any positive u{width} bound, {narrowed} >= {limit} is false.",
            "Narrowing before validation aliases an out-of-range input to zero",
            f"Pass {value} with a nonempty range.", "The rejection branch treats this input like zero.",
            f"Compare the results for 0 and {value}.", "Compare at the original width before casting.")


def _method(call, method):
    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == method:
        if isinstance(call.func.value, ast.Name):
            return call.func.value.id
    return None


def _fanout(fn, loop):
    if not isinstance(loop.target, ast.Name) or len(loop.body) != 1:
        return
    receiver = loop.target.id
    stmt = loop.body[0]
    guard = stmt if isinstance(stmt, ast.Try) else None
    if guard:
        if len(guard.body) != 1:
            return
        stmt = guard.body[0]
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Await):
        return
    call = stmt.value.value
    if _method(call, "send_json") != receiver or len(call.args) != 1 or not isinstance(call.args[0], ast.Name):
        return
    yield _proof(
        "serial_send", [stmt.lineno, loop.lineno],
        f"The for loop awaits {receiver}.send_json before advancing. With two peers and the "
        "first send pending, only one send starts.",
        "One stalled send delays every later recipient",
        "Hold the first of two sends pending.", "The second peer receives no update until the first finishes.",
        "Block one peer with an event and check whether the other starts sending.",
        "Use bounded per-peer delivery or a send deadline.")
    if loop is not fn.body[0] or not any(a.arg == call.args[0].id for a in fn.args.args):
        return
    if not guard or len(guard.handlers) != 1 or guard.finalbody:
        return
    handler = guard.handlers[0]
    if not isinstance(handler.type, ast.Name) or handler.type.id != "Exception" or len(handler.body) != 1:
        return
    action = handler.body[0]
    if not isinstance(action, ast.Expr) or not isinstance(action.value, ast.Call):
        return
    remove = action.value
    if not any(_method(remove, op) for op in ("disconnect", "remove", "discard")):
        return
    if not any(isinstance(arg, ast.Name) and arg.id == receiver for arg in remove.args):
        return
    yield _proof(
        "send_exception", [handler.lineno, action.lineno, stmt.lineno],
        f"A JSON serialization TypeError from send_json is an Exception. The only handler calls "
        f"{remove.func.attr} on {receiver} without re-raising.",
        "Serialization errors take the same removal path as disconnects",
        "Send a payload containing a non-JSON value to a connected peer.",
        "A healthy peer can be removed even though the message caused the failure.",
        "Simulate a serialization TypeError and check peer membership.",
        "Validate serialization separately and remove peers only for transport failures.")


def _receive(fn, guard):
    if len(guard.handlers) != 1 or not isinstance(guard.handlers[0].type, ast.Name):
        return
    handler = guard.handlers[0]
    if handler.type.id != "WebSocketDisconnect":
        return
    if any(isinstance(n, (ast.Return, ast.Raise)) for stmt in guard.finalbody for n in ast.walk(stmt)):
        return
    first = guard.body[0]
    if isinstance(first, ast.While) and isinstance(first.test, ast.Constant) and first.test.value is True:
        first = first.body[0]
    if not isinstance(first, (ast.Assign, ast.Expr)) or not isinstance(first.value, ast.Await):
        return
    recv = first.value.value
    peer = _method(recv, "receive_json")
    if not any(arg.arg == peer and isinstance(arg.annotation, ast.Name)
               and arg.annotation.id == "WebSocket" for arg in fn.args.args):
        return
    if any(isinstance(node, ast.Name) and node.id == peer and isinstance(node.ctx, ast.Store)
           and node.lineno < recv.lineno for node in ast.walk(fn)):
        return
    if recv.args or recv.keywords:
        return
    yield _proof(
        "json_frame", [recv.lineno, handler.lineno, fn.lineno],
        f"On text '{{', {peer}.receive_json() raises JSONDecodeError. The only except clause "
        "matches WebSocketDisconnect, a different exception type.",
        "Malformed JSON escapes the WebSocket handler",
        "Send an incomplete JSON object as a text frame.",
        "The receive loop exits with an unhandled decoding error, even if cleanup runs.",
        "Send malformed text and assert a controlled response or close.",
        "Catch JSONDecodeError at the frame boundary and explicitly reject the frame.")


def _lookup_consumer(producer, returned, consumers, sites):
    """A nonempty array survives an emptiness check in a direct caller."""
    if not isinstance(producer, ast.FunctionDef):
        return
    linked = sites(returned.lineno)
    for line in linked:
        if line not in consumers:
            continue
        stmt, guard, use = consumers[line]
        value = stmt.value
        if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id == producer.name and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)):
            continue
        var = stmt.targets[0].id
        if not (isinstance(guard, ast.If) and not guard.orelse and isinstance(guard.test, ast.UnaryOp)
                and isinstance(guard.test.op, ast.Not) and isinstance(guard.test.operand, ast.Name)
                and guard.test.operand.id == var and len(guard.body) == 1 and isinstance(guard.body[0], ast.Return)):
            continue
        if use.lineno in linked and _method(getattr(use, "value", None), "get") == var:
            return [line, guard.lineno, use.lineno], var


def _json_lookup(tree, sites):
    """Propagate one valid non-object fixture along a short, straight-line success path."""
    sample = json.loads("[1]")
    consumers = {first.lineno: (first, second, third) for fn in tree.body if isinstance(fn, ast.FunctionDef)
                 for first, second, third in zip(fn.body, fn.body[1:], fn.body[2:]) if isinstance(first, ast.Assign)}
    for block in ast.walk(tree):
        statements = getattr(block, "body", None)
        if not isinstance(statements, list):
            continue
        for i, stmt in enumerate(statements):
            if not isinstance(stmt, ast.Try) or len(stmt.body) != 1 or stmt.orelse or stmt.finalbody:
                continue
            assignment = stmt.body[0]
            if not isinstance(assignment, ast.Assign) or len(assignment.targets) != 1:
                continue
            target, decode = assignment.targets[0], assignment.value
            if not isinstance(target, ast.Name) or _method(decode, "loads") != "json":
                continue
            if len(decode.args) != 1 or decode.keywords or not _method(decode.args[0], "read_text"):
                continue
            name = target.id
            related = [assignment.lineno]
            for nxt in statements[i+1:i+6]:
                expr = nxt.test if isinstance(nxt, ast.If) else getattr(nxt, "value", None)
                if isinstance(expr, ast.Compare) and len(expr.ops) == 1:
                    if (isinstance(expr.ops[0], ast.In) and isinstance(expr.left, ast.Constant)
                            and isinstance(expr.comparators[0], ast.Name) and expr.comparators[0].id == name
                            and isinstance(nxt, ast.If) and not nxt.orelse and expr.left.value not in sample):
                        related.append(nxt.lineno)
                        continue
                    expr = expr.left
                lookup = _method(expr, "get")
                if (isinstance(nxt, ast.Return) and isinstance(expr, ast.Name) and expr.id == name
                        and (consumer := _lookup_consumer(block, nxt, consumers, sites))):
                    uses, lookup = consumer
                    related.extend(uses)
                elif lookup != name:
                    lookup = None
                if lookup and not hasattr(sample, "get"):
                    yield _proof(
                        "json_shape", [*related, nxt.lineno],
                        f"Valid JSON [1] decodes successfully, bypassing the parse error handler. "
                        f"The nonempty list reaches {lookup}.get and raises AttributeError.",
                        "An array in the JSON file breaks the object lookup",
                        "Read a file containing [1].", "The reader raises instead of handling invalid data.",
                        "Load an array and check for a controlled invalid-data result.",
                        "Check that the decoded root is a dict before using mapping methods.")
                    break
                if (not isinstance(nxt, ast.Assign) or not all(isinstance(t, ast.Name) for t in nxt.targets)
                        or any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(nxt))):
                    break


def _python(lines, sites):
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, RecursionError):
        return
    if any(isinstance(n, ast.Import) and any(a.name == "json" and not a.asname for a in n.names)
           for n in tree.body):
        yield from _json_lookup(tree, sites)
    if not any(isinstance(n, ast.ImportFrom) and n.module in ("fastapi", "starlette.websockets")
               and any(a.name == "WebSocket" and not a.asname for a in n.names) for n in ast.walk(tree)):
        return
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        for stmt in fn.body:
            if isinstance(stmt, ast.For):
                yield from _fanout(fn, stmt)
            if isinstance(stmt, ast.Try):
                yield from _receive(fn, stmt)


def _empty_option(lines, number, option, argument):
    """Trace the empty suffix through a straight-line shell case arm."""
    tail = [s.strip() for s in lines[number:number+6]]
    if not tail or not (bind := re.fullmatch(r'(\w+)="\$\{' + argument + '#' + option + r'\}"', tail[0])):
        return
    variable = bind[1]
    i = 1
    if i < len(tail) and re.fullmatch(variable + r'="\$\{' + variable + r'#[\w.-]+\}"', tail[i]):
        i += 1
    if i < len(tail) and re.fullmatch(r'mkdir -p "[^"]+"', tail[i]):
        i += 1
    if i >= len(tail) or not re.fullmatch(
            r"""printf\s+'%s\\n'\s+"\$""" + variable + r'"\s*>\s*"[^"]+"', tail[i]):
        return
    i_exit = i + 1
    if i_exit < len(tail) and re.fullmatch(r'echo "[^"]+" >&2', tail[i_exit]):
        i_exit += 1
    if i_exit >= len(tail) or tail[i_exit] != "exit 0":
        return
    yield _proof(
        "empty_option", [number, number+1, number+i+1, number+i_exit+1],
        f"{option}* accepts {option} alone. Removing the prefix gives {variable}='' and printf writes a newline.",
        "An empty option value can overwrite saved state", f"Run with {option} and a nonempty state file.",
        "The previous contents are replaced by a blank line and the command reports success.",
        "Check the exit status and original contents when the value is empty.",
        "Reject an empty normalized argument before opening the destination.")


def _branches(lines, changed):
    """Record path requirements, not conclusions about commands or side effects."""
    stack = []
    pending = []
    quoted = False
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if quoted:
            if line.count("'") % 2:
                quoted = False
            continue
        if not line or line.startswith("#"):
            continue
        if line.count("'") % 2:
            quoted = True
            continue
        if number in changed and number > 1 and (arm := re.fullmatch(r"(--[\w-]+=)\*\)", line)):
            start = number - 2
            while start > 0 and re.fullmatch(r"--[\w-]+\) [^;]+ ;;", lines[start].strip()):
                start -= 1
            if case := re.fullmatch(r'case "\$(\w+)" in', lines[start].strip()):
                yield from _empty_option(lines, number, arm[1], case[1])
        match = re.fullmatch(r"(if|elif) (.{1,140});\s*then", line)
        if match and match[1] == "if":
            stack.append([(number, match[2], True)])
        elif stack and (match or line == "else"):
            branch = stack[-1]
            child, condition, active = branch[-1]
            if not active:
                return
            branch[-1] = (child, condition, False)
            if match:
                branch.append((number, match[2], True))
        elif stack and line == "fi":
            stack.pop()
            if not stack:
                yield from pending
                pending.clear()
        elif (stack and number in changed and len(stack) <= 8
              and not re.match(r"(?:echo|printf|local|log|warn|info|ok)\b", line)
              and re.match(r"(?:\w+ |\(\( )", line)):
            route = [item for branch in stack for item in branch]
            if len(route) <= 8:
                fact = ", ".join(f"{cmd}={str(ok).lower()}" for _, cmd, ok in route)
                pending.append(dict(kind="branch", lines=[number, *(n for n, _, _ in route)],
                                    fact=f"Reaching this command requires these branch results: {fact}."))


def _socket(lines, suffix):
    """Only a returned object with a single guarded send after a direct synchronous start."""
    try:
        from tree_sitter import Parser
        root = Parser(_language(*_GRAMMARS[suffix])).parse("\n".join(lines).encode()).root_node
    except (ImportError, OSError, RuntimeError, ValueError):
        return
    if root.has_error:
        return
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type != "method_definition":
            continue
        method = node.text.decode().strip()
        if len(method) > 500:
            continue
        match = re.fullmatch(
            r"send\((\w+)\)\s*\{\s*if\s*\((\w+)\.readyState\s*===\s*WebSocket\.OPEN\)\s*"
            r"\{\s*\2\.send\((?:\1|JSON\.stringify\(\1\))\);?\s*\}\s*\}", method)
        if not match or node.parent.type != "object" or node.parent.parent.type != "return_statement":
            continue
        returned = node.parent.parent
        call = returned.prev_named_sibling
        if not call or call.type != "expression_statement":
            continue
        invocation = re.fullmatch(r"(\w+)\(\);?", call.text.decode())
        if not invocation:
            continue
        start = call.prev_named_sibling
        if not start or start.type != "function_declaration":
            continue
        if start.child_by_field_name("name").text.decode() != invocation[1] or start.text.startswith(b"async"):
            continue
        body = start.child_by_field_name("body").named_children
        if not body:
            continue
        bind = body[0]
        # A local false flag cannot cause an early return on the first call.
        early = re.fullmatch(r"if\s*\((\w+)\)\s*return;", bind.text.decode())
        scope = returned.parent.named_children
        setup = [s.text.decode() for s in scope if s.end_byte <= start.start_byte]
        if not all(re.fullmatch(r"let \w+(?: = (?:true|false|null|\d+))?;", stmt) for stmt in setup):
            continue
        if f"let {match[2]};" not in setup:
            continue
        if early:
            if len(body) < 2 or f"let {early[1]} = false;" not in setup:
                continue
            bind = body[1]
        if not re.fullmatch(rf"{match[2]}\s*=\s*new WebSocket\(\w+\);?", bind.text.decode()):
            continue
        if any(re.search(rf"\b{match[2]}\s*=(?!=)", stmt.text.decode()) for stmt in body[2 if early else 1:]):
            continue
        guard = node.child_by_field_name("body").named_children[0]
        yield _proof(
            "socket_state", [guard.start_point.row+1, guard.end_point.row, node.start_point.row+1,
                             call.start_point.row+1, bind.start_point.row+1],
            f"{invocation[1]}() runs synchronously. {match[2]} is assigned before return. "
            "An immediate send sees CONNECTING (0), so the OPEN (1) branch is skipped "
            "and the method returns undefined.",
            "Messages sent while connecting are silently dropped", "Call send immediately after construction.",
            "No message is sent or queued and the caller receives no failure signal.",
            "Keep the socket connecting, send once, then open and count deliveries.",
            "Queue until open or explicitly reject sends in non-open states.")


def inspect_behavior(flow, anchors):
    """Emit a witness only for a changed statement matching the indexed snapshot."""
    files = defaultdict(dict)
    for name, row in anchors.items():
        lines = flow.lines.get(row.path, ())
        if 1 <= row.line <= len(lines) and lines[row.line-1] == row.content:
            files[row.path][row.line] = name
    for path, changed in files.items():
        lines = flow.lines[path]
        suffix = PurePosixPath(path).suffix
        if suffix == ".py":
            items = _python(lines, lambda n: [i for p, i in flow.path_sites(path, n) if p == path])
        elif suffix == ".rs":
            items = _narrowing(lines, changed)
        elif suffix in (".sh", ".bash"):
            items = _branches(lines, changed)
        elif suffix in (".js", ".mjs", ".ts", ".tsx", ".jsx"):
            items = _socket(lines, suffix)
        else:
            continue
        for item in items:
            number, *related = item.pop("lines")
            if number in changed:
                yield dict(anchor=changed[number], related=sorted(set(related) - {number}), **item)
