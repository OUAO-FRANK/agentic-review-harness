"""Bounded counterexamples for the critic. Never run the submitted program."""

import re

from .flow import _JS, _JS_SCOPES, _syntax_tree


_FIELD = re.compile(r"if\s*\(\s*(\w+)\.(\w+)\s*\)\s*\{")
_PATH = re.compile(
    r"const\s+(\w+)\s*=\s*(?:\w+\.)?(?:join|resolve)\(\s*(?:\w+\.)?tmpdir\(\)"
    r"""(?:\s*,\s*['"][\w./-]+['"])*\s*,\s*(\w+\.\w+)\s*\);?"""
)


def _branch(statement, obj, field):
    """A plain object is truthy even when its own property is falsy."""
    body = statement.child_by_field_name("consequence")
    fallback = statement.next_named_sibling
    if (statement.child_by_field_name("alternative") or not body or not body.named_children
            or not fallback or fallback.type != "return_statement"):
        return
    inner = body.named_children[-1]
    if inner.type != "return_statement" or fallback.start_point.row - statement.start_point.row > 24:
        return
    member = rf"\b{obj}\.{field}\b"
    if (not re.search(member, inner.text.decode()) or re.search(member, fallback.text.decode())
            or not re.search(rf"\b{obj}\b", fallback.text.decode())):
        return
    cases = dict(inputs=[{field: v} for v in (1, 0, False, "")],
                 check=f"At this test {obj}.{field} selects the branch only for the first input. "
                       "Compare the field and fallback returns. Check reachability and the output contract.")
    for arm in body.named_children[:-1]:
        if re.fullmatch(rf"""if\s*\(\s*typeof\s+{member}\s*===\s*["']string["']\s*\)\s*return\s+{member};?""",
                        arm.text.decode().strip()):
            cases["type_check"] = arm.text.decode()
            cases["check"] += (" Compare the same field with 'x' and an empty string. Both have the "
                               "explicitly handled type. Compute the value returned by each path.")
            if (re.fullmatch(rf"return\s+JSON\.stringify\(\s*{member}(?:\s*,\s*(?:null|\d+))*\s*\);?",
                             inner.text.decode().strip()) and
                    re.fullmatch(rf"return\s+JSON\.stringify\(\s*{obj}(?:\s*,\s*(?:null|\d+))*\s*\);?",
                                 fallback.text.decode().strip())):
                cases["field"] = field
                cases["execution"] = (
                    f"At the changed guard, {obj}.{field} = '' is falsy. The nested typeof check is "
                    "unreachable for this input. Execution falls through to serialization of the whole "
                    "object. A non-empty string instead reaches the direct string return. Verify the "
                    "interface contract and callers independently."
                )
            return cases, [fallback, inner, arm]
    return cases, [fallback, inner]


def _write(statement, root, key):
    """Follow a directory into a write, including one derived filename in a callback."""
    block = statement.parent
    if block.type != "statement_block":
        return
    pending = [(block, {root: []})]
    start = statement.start_point.row
    while pending:
        item, paths = pending.pop()
        if item.end_point.row <= start:
            continue
        if item.start_point.row > start + 64:
            break
        if item.type in _JS_SCOPES:
            params = item.child_by_field_name("parameters") or item.child_by_field_name("parameter")
            if params and paths.keys() & set(re.findall(r"\w+", params.text.decode())):
                continue
        if item.type == "statement_block":
            paths = paths.copy()
        if item.type in ("lexical_declaration", "variable_declaration"):
            for declaration in item.named_children:
                if name := declaration.child_by_field_name("name"):
                    for local in re.findall(r"\w+", name.text.decode()):
                        paths.pop(local, None)
        if root in paths and item.type == "lexical_declaration" and item.start_point.row == item.end_point.row:
            binding = re.fullmatch(rf"const\s+(\w+)\s*=\s*[\w.]+\(\s*{root}\s*,.+\);?", item.text.decode())
            if binding:
                paths[binding[1]] = [item]
        if item.type == "call_expression":
            callee = item.child_by_field_name("function")
            args = item.child_by_field_name("arguments")
            if (args and len(args.named_children) >= 2 and callee and
                    re.fullmatch(rb"(?:\w+\.)?writeFile(?:Sync)?", callee.text)):
                target = args.named_children[0].text.decode()
                if target in paths:
                    cases = dict(shared_key=key,
                                 inputs=[{"source": s, key: "demo", "file": "data.txt", "bytes": "content-" + s}
                                         for s in ("one", "two")],
                                 check="Compare two different sources with equal key and relative file under "
                                       "one temp root. Check uniqueness, path transformation, write flags and "
                                       "cleanup. Trace a read after the second write. The two fixtures have "
                                       "different bytes. Verify whether the callers can supply both.")
                    return cases, [*paths[target], item]
        pending.extend((child, paths) for child in reversed(item.named_children))


def _subscription(flow, path, number, text):
    """Pair setup with an explicit subscription collector and disposer on the same receiver."""
    call = re.fullmatch(r"(\w+)\.(init|start|attach|mount)\(.*\);?", text.strip())
    if not call or not flow.links.get((path, number)):
        return
    receiver = call[1]
    preceding = "\n".join(flow.lines[path][max(0, number - 10):number - 1])
    if re.search(rf"\b{receiver}\.(?:destroy|dispose|stop|detach|unmount)\s*\(", preceding):
        return
    sites = list(flow.sites(path, number))
    for file, n in sites:
        lines = flow.lines[file]
        push = re.search(r"this\.(\w+)\.push\(", lines[n-1])
        if not push or not re.search(r"\.subscribe\(", " ".join(lines[n-1:n+1])):
            continue
        if not any(p == file and i <= n and re.search(rf"\b{call[2]}\s*\(", lines[i-1])
                   for p, i in flow.links[path, number]):
            continue
        for p, cleanup in sites:
            if p != file or f"this.{push[1]}.forEach(" not in lines[cleanup-1]:
                continue
            effects = [(file, n), (file, cleanup)]
            if ".subscribe(" in lines[n]:
                effects.append((file, n+1))
            return dict(subscription=receiver, inputs=["first setup", "second setup before cleanup"],
                        check="Locate disposal before the second subscription. Count callbacks on the next "
                              "update. Reject the claim if setup is unique, guarded or paired with disposal."), effects


def counterexample(draft, flow):
    """Return hypothetical inputs and exact independent source locations, never a verdict."""
    path, line, text = draft["path"], draft["line"], draft["evidence"]
    lines = flow.lines.get(path, ())
    for obs in flow.observations.get((path, line), ()):
        if obs["kind"] == "unchecked" and obs["related"]:
            step = next((s.strip() for s in reversed(lines[max(0, line-18):line-1])
                         if s.lstrip().startswith("- name:")), "")
            if re.search(r"validat|verif|check", step, re.I):
                return dict(step=step[:120], inputs=["valid sibling", "second field absent"],
                            check="Check exit status after parsing a valid document with the field absent. "
                                  "Does the named validation step enforce a value or only parse the file?"), [
                    (path, n) for n in obs["related"]
                ]
    if not (path.endswith(_JS) and 1 <= line <= len(lines) and lines[line-1] == text and len(text) <= 360):
        return
    branch, path_key = _FIELD.fullmatch(text.strip()), _PATH.fullmatch(text.strip())
    if not (branch or path_key):
        return _subscription(flow, path, line, text)
    tree = _syntax_tree(path, "\n".join(lines))
    if not tree:
        return
    point = (line-1, len(text) - len(text.lstrip()))
    node = tree.named_descendant_for_point_range(point, point)
    if not node:
        return
    if branch and node.type == "if_statement":
        result = _branch(node, *branch.groups())
    elif path_key and node.type == "lexical_declaration":
        result = _write(node, *path_key.groups())
    else:
        return
    if result:
        cases, effects = result
        if all(item.start_point.row == item.end_point.row and item.start_point.row + 1 != line
               and item.text.decode() in lines[item.start_point.row] for item in effects):
            return cases, [(path, item.start_point.row + 1) for item in effects]
