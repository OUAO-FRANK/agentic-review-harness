"""Bounded interpretation of side-effect-free primitive operations in source evidence.

Repository expressions are parsed as data. No calls, imports, bytecode or test scripts
are executed. Unknown constructs stop a proof rather than supplying a guessed value.
"""
import ast
from dataclasses import dataclass
import operator


class Unknown(ValueError):
    """The syntax or a value lies outside the supported interpretation."""


_COMPARISONS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}
_MATH = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}
_FLOW_OPS = {node.__name__: operation for node, operation in _MATH.items()}
_JS_MATH = {b"+": operator.add, b"-": operator.sub, b"*": operator.mul}


@dataclass(frozen=True)
class Projection:
    """Operations on one unresolved return value, in the order a consumer applies them."""
    steps: tuple = ()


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
        # A pending result is not a known argument, condition or assertion target.
        if isinstance(env[node.id], Projection):
            raise Unknown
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


def projected(node, env, observe, depth=0):
    """Recognize a simple expression over one resolved call, never arbitrary effects."""
    if depth > 16:
        raise Unknown
    if isinstance(node, ast.Name) and isinstance(env.get(node.id), Projection):
        return env[node.id]
    if isinstance(node, ast.Call):
        observe(node)
        return Projection()
    if isinstance(node, ast.BinOp) and type(node.op) in _MATH:
        left = projected(node.left, env, observe, depth + 1)
        right = projected(node.right, env, observe, depth + 1)
        reverse = isinstance(right, Projection)
        result, other = (right, left) if reverse else (left, right)
        if isinstance(result, Projection):
            if len(result.steps) >= 16:
                raise Unknown
            step = {"op": type(node.op).__name__, "operand": integer(other), "reverse": reverse,
                    "line": node.lineno}
            return Projection((*result.steps, step))
        return integer(_MATH[type(node.op)](integer(left), integer(right)))
    return literal(node, env)


def apply_flow(result, call):
    """Compare the value at the assertion, retaining the callee's original result."""
    if not call.get("flow") or "value" not in result:
        return result
    value = result["value"]
    for step in call["flow"]:
        operation = _FLOW_OPS.get(step["op"])
        if operation is None:
            raise Unknown
        left, right = integer(value), integer(step["operand"])
        value = integer(operation(right, left) if step["reverse"] else operation(left, right))
    return {**result, "raw_value": result["value"], "value": value}


def python_parameters(function, args):
    params = function.args
    if (function.decorator_list or params.kwonlyargs or params.kwarg or params.vararg
            or params.defaults or params.posonlyargs or len(params.args) != len(args)
            or len({arg.arg for arg in params.args}) != len(args)
            or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(function))):
        raise Unknown
    return dict(zip((arg.arg for arg in params.args), args, strict=True))


def python_return(function, args):
    """Follow an observed path up to the return expression without invoking any code."""
    env = python_parameters(function, args)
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


def _number_annotation(annotation):
    if annotation is not None:
        if annotation.named_child_count != 1 or annotation.named_children[0].text != b"number":
            raise Unknown


def _parameter_name(node):
    if node is None:
        raise Unknown
    if node.type == "required_parameter":
        if node.child_by_field_name("value") is not None:
            raise Unknown
        _number_annotation(node.child_by_field_name("type"))
        node = node.child_by_field_name("pattern")
    if node is None or node.type != "identifier":
        raise Unknown
    return node.text


def js_result(function, args):
    """Evaluate a synchronous JS or TS function over the exact safe-integer subset."""
    if function.child_by_field_name("type_parameters") or any(c.type == "async" for c in function.children):
        raise Unknown
    _number_annotation(function.child_by_field_name("return_type"))
    params = function.child_by_field_name("parameters")
    parameters = params.named_children if params else [function.child_by_field_name("parameter")]
    names = [_parameter_name(p) for p in parameters]
    if len(args) != len(names) or len(set(names)) != len(names):
        raise Unknown
    env = dict(zip(names, args, strict=True))
    body = function.child_by_field_name("body")
    line = body.start_point.row + 1
    if body.type == "statement_block":
        if body.named_child_count != 1:
            raise Unknown
        statement = body.named_children[0]
        if statement.type != "return_statement" or statement.named_child_count != 1:
            raise Unknown
        line = statement.start_point.row + 1
        body = statement.named_children[0]

    def expression(node, depth=0):
        if depth > 12:
            raise Unknown
        if node.type == "parenthesized_expression" and node.named_child_count == 1:
            return expression(node.named_children[0], depth+1)
        if node.type == "identifier" and node.text in env:
            return env[node.text]
        if node.type == "binary_expression":
            op = node.child_by_field_name("operator").text
            if op in _JS_MATH:
                left = expression(node.child_by_field_name("left"), depth+1)
                right = expression(node.child_by_field_name("right"), depth+1)
                value = integer(_JS_MATH[op](left, right))
                # Strict JS assertions distinguish -0 from +0. Python int cannot.
                if op == b"*" and value == 0 and (left < 0 or right < 0):
                    raise Unknown
                return value
        return js_integer(node)

    return {"value": expression(body), "line": line, "branches": []}
