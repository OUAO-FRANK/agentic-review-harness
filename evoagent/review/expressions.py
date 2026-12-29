"""Bounded interpretation of side-effect-free primitive operations in source evidence.

Repository expressions are parsed as data. No calls, imports, bytecode or test scripts
are executed. Unknown constructs stop a proof rather than supplying a guessed value.
"""
import ast
import operator


class Unknown(ValueError):
    """The syntax or a value lies outside the supported interpretation."""


_COMPARISONS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}
_MATH = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}


def integer(value):
    if type(value) is not int or abs(value) >= 2**53:
        raise Unknown
    return value


def literal(node, env, depth=0):
    if depth > 16:
        raise Unknown
    def child(part):
        return literal(part, env, depth+1)
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None or type(value) is bool or (isinstance(value, str) and len(value) <= 512):
            return value
        return integer(value)
    if isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) <= 64:
        elements = [child(part) for part in node.elts]
        return elements if isinstance(node, ast.List) else tuple(elements)
    if isinstance(node, ast.UnaryOp):
        value = child(node.operand)
        if isinstance(node.op, ast.Not):
            return not value
        if isinstance(node.op, ast.USub):
            return -integer(value)
    if isinstance(node, ast.BinOp) and type(node.op) in _MATH:
        return integer(_MATH[type(node.op)](integer(child(node.left)), integer(child(node.right))))
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        first, other = child(node.left), child(node.comparators[0])
        comparison = type(node.ops[0])
        if comparison in _COMPARISONS:
            return _COMPARISONS[comparison](first, other)
        if other is None and comparison in (ast.Is, ast.IsNot):
            return (first is other) == (comparison == ast.Is)
    if isinstance(node, ast.Subscript):
        seq = child(node.value)
        if isinstance(seq, (tuple, list, str)):
            return seq[integer(child(node.slice))]
    raise Unknown


def python_return(function, args):
    """Follow an observed path up to the return expression without invoking any code."""
    params = function.args
    if (function.decorator_list or params.kwonlyargs or params.kwarg or params.vararg
            or params.defaults or params.posonlyargs or len(params.args) != len(args)
            or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(function))):
        raise Unknown
    env = dict(zip((arg.arg for arg in params.args), args, strict=True))
    branches = []
    statements = list(reversed(function.body))
    line = function.lineno
    try:
        while statements:
            node = statements.pop()
            line = node.lineno
            if isinstance(node, ast.Return):
                return node.value, env, {"line": line, "branches": branches}
            if isinstance(node, ast.If):
                taken = bool(literal(node.test, env))
                branches.append({"line": line, "taken": taken})
                statements.extend(reversed(node.body if taken else node.orelse))
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                env[node.targets[0].id] = literal(node.value, env)
            elif not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
                raise Unknown
    except IndexError:
        return None, env, {"error": "IndexError", "line": line, "branches": branches}
    return None, env, {"line": line, "branches": branches}


def python_result(function, args):
    node, env, outcome = python_return(function, args)
    if "error" not in outcome:
        try:
            outcome["value"] = literal(node, env) if node else None
        except IndexError:
            outcome["error"] = "IndexError"
    return outcome


def js_integer(node):
    if node.type == "number" and node.text.isdigit() and len(node.text) < 17:
        if node.text.startswith(b"0") and len(node.text) > 1:
            raise Unknown
        return integer(int(node.text))
    raise Unknown


def js_result(function, args):
    """The JS adapter handles only exact, safe-integer arithmetic and simple returns."""
    params = function.child_by_field_name("parameters").named_children
    body = function.child_by_field_name("body").named_children
    if (len(args) != len(params) or any(p.type != "identifier" for p in params)
            or len(body) != 1 or body[0].type != "return_statement" or len(body[0].named_children) != 1):
        raise Unknown
    env = dict(zip((p.text for p in params), args, strict=True))

    def expression(node, depth=0):
        if depth > 12:
            raise Unknown
        if node.type == "identifier" and node.text in env:
            return env[node.text]
        if node.type == "binary_expression":
            op = node.child_by_field_name("operator").text
            math = {b"+": operator.add, b"-": operator.sub, b"*": operator.mul}
            if op in math:
                return integer(math[op](
                    expression(node.child_by_field_name("left"), depth+1),
                    expression(node.child_by_field_name("right"), depth+1)))
        return js_integer(node)

    return {"value": expression(body[0].named_children[0]),
            "line": body[0].start_point.row+1, "branches": []}
