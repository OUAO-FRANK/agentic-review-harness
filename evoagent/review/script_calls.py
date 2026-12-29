"""Resolve a literal assertion against a named JS or TS export in the pinned tree."""
import posixpath

from .expressions import Unknown, js_integer
from .tree_sitter_context import source_root

_TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")
SCRIPT_EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs") + _TYPESCRIPT
# A TypeScript import can name its emitted JavaScript. Never break ties by guessing
# a compiler configuration when two possible targets are present.
_EMITTED = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}


def _resolve(path, module, sources, gaps):
    target = posixpath.normpath(posixpath.join(posixpath.dirname(path), module))
    stem, ext = posixpath.splitext(target)
    options = [target]
    if path.endswith(_TYPESCRIPT):
        if not ext:
            options.extend(base + suffix for base in (target, target + "/index") for suffix in SCRIPT_EXTENSIONS)
        else:
            options.extend(stem + suffix for suffix in _EMITTED.get(ext, ()))
    matches = [name for name in options if name in sources]
    if len(matches) > 1:
        gaps.add("ambiguous-module")
    return matches[0] if len(matches) == 1 else None


def _imports(statement):
    if any(child.type == "type" for child in statement.children):
        return
    source = statement.child_by_field_name("source")
    clause = statement.named_children[0]
    if not source or clause.type != "import_clause":
        return
    module = source.text[1:-1].decode()
    for names in clause.named_children:
        if names.type == "identifier":
            yield names.text, module, "default"
        elif names.type == "named_imports":
            for item in names.named_children:
                if item.type != "import_specifier" or any(c.type == "type" for c in item.children):
                    continue
                name = item.child_by_field_name("name")
                local = item.child_by_field_name("alias") or name
                yield local.text, module, name.text.decode()


def _export(statement):
    declaration = statement.child_by_field_name("declaration")
    if not declaration or any(c.type == "default" for c in statement.children):
        return None
    if declaration.type == "function_declaration":
        return declaration.child_by_field_name("name").text.decode(), declaration
    if declaration.type == "lexical_declaration" and declaration.named_child_count == 1:
        if declaration.child_by_field_name("kind").type != "const":
            return None
        entry = declaration.named_children[0]
        name = entry.child_by_field_name("name")
        value = entry.child_by_field_name("value")
        if name and name.type == "identifier" and value and value.type == "arrow_function":
            return name.text.decode(), value
    return None


def _call(node):
    if node.type != "call_expression" or node.child_by_field_name("optional_chain"):
        raise Unknown
    arguments = node.child_by_field_name("arguments")
    if arguments.type != "arguments":
        raise Unknown
    return node.child_by_field_name("function"), arguments.named_children


def _assertion(statement, imports):
    check, args = _call(statement.named_children[0])
    if check.type == "identifier":
        runner = imports.get(check.text)
        if runner not in {("vitest", "it"), ("vitest", "test"), ("node:test", "test")}:
            raise Unknown
        if len(args) != 2 or args[0].type != "string" or args[1].type != "arrow_function":
            raise Unknown
        callback = args[1]
        params = callback.child_by_field_name("parameters")
        if not params or params.named_child_count:
            raise Unknown
        body = callback.child_by_field_name("body")
        if body.type == "statement_block":
            if body.named_child_count != 1 or body.named_children[0].type != "expression_statement":
                raise Unknown
            body = body.named_children[0].named_children[0]
        check, args = _call(body)
    if check.type != "member_expression" or check.child_by_field_name("optional_chain"):
        raise Unknown
    receiver = check.child_by_field_name("object")
    method = check.child_by_field_name("property").text
    if method == b"equal" and len(args) == 2 and imports.get(receiver.text) == ("node:assert/strict", "default"):
        return args
    if method == b"toBe" and len(args) == 1:
        expect, observed = _call(receiver)
        if imports.get(expect.text) == ("vitest", "expect") and len(observed) == 1:
            return observed[0], args[0]
    raise Unknown


def script_calls(path, text, sources, definitions, gaps):
    root = source_root(text, posixpath.splitext(path)[1])
    if root.has_error:
        raise SyntaxError
    imports, locations = {}, {}
    exports, statements = [], []
    for node in root.named_children:
        if node.type == "comment":
            continue
        if node.type == "import_statement":
            for local, module, name in _imports(node):
                if local in imports:
                    gaps.add("ambiguous-binding")
                    return
                imports[local] = (module, name)
                locations[local] = node.start_point.row + 1
        elif node.type == "export_statement":
            symbol = _export(node)
            if symbol:
                exports.append((*symbol, node))
        elif node.type == "expression_statement":
            statements.append(node)
        else:
            return

    if not statements:
        for name, function, node in exports:
            definitions[path, name].append((node.start_point.row + 1, node.end_point.row + 1, function))
        return
    # Do not interpret modules with side effects, rebinding or a second test
    # whose reachability could depend on the first one.
    if exports or len(statements) != 1:
        return
    try:
        actual, expected = _assertion(statements[0], imports)
        callee, args = _call(actual)
        if callee.type != "identifier" or callee.text not in imports:
            return
        module, name = imports[callee.text]
        if not module.startswith(("./", "../")):
            return
        target = _resolve(path, module, sources, gaps)
        if target:
            yield target, name, {
                "path": path, "line": actual.start_point.row + 1, "test": True, "blocker": None,
                "import_line": locations[callee.text], "expected": js_integer(expected),
                "args": [js_integer(arg) for arg in args],
            }
    except Unknown:
        return
