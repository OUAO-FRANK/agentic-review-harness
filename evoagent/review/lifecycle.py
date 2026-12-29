"""Conservative single-class lifecycle observations. These are evidence, not verdicts."""

import re
from collections import Counter
from typing import NamedTuple


class _Body(NamedTuple):
    params: str
    code: str
    start: int

    def line(self, match, group=0):
        return self.start + self.code.count("\n", 0, match.start(group))


def _blocks(source, pattern, *, members=False):
    for match in re.finditer(pattern, source.code):
        if members and source.code.count("{", 0, match.start()) != source.code.count("}", 0, match.start()):
            continue
        depth = 1
        for brace in re.compile(r"[{}]").finditer(source.code, match.end()):
            depth += 1 if brace[0] == "{" else -1
            if not depth:
                yield match[1], _Body(match.groupdict().get("params", ""), source.code[match.end():brace.start()],
                                      source.start + source.code.count("\n", 0, match.end()))
                break


def _member(owner, pattern):
    for match in re.finditer(pattern, owner.code, re.M):
        prefix = owner.code[:match.start()]
        if prefix.count("{") == prefix.count("}"):
            return match
    return None


_GATE = re.compile(r"\b(?:lock|Wait|WaitAsync|Enter|EnterAsync|LockAsync|Interlocked|Monitor|Mutex)\b")
_COPY = re.compile(
    r"(?:^|[;{])\s*(?:await\s+)?(?:this\.)?(\w+)\(\s*\)\s*;\s*"
    r"((?:this\.)?(\w+)\s*=\s*new\s*\w*\([^;]*\));\s*"
    r"(await\s+\w+\.CopyToAsync\(\s*(?:this\.)?\3\s*(?:,[^;]*)?\));\s*"
    r"((?:this\.)?\3\.\w+)", re.M)


def _overlap(owner, methods):
    for name, body in methods.items():
        copy = _COPY.search(body.code)
        if not copy or _GATE.search(body.code) or re.search(r"\b(?:if|return|throw)\b", body.code[:copy.start()]):
            continue
        cleanup = methods.get(copy[1])
        field = copy[3]
        if not cleanup or cleanup.params.strip() or re.search(rf"\b{field}\b", body.params):
            continue
        declaration = _member(owner, rf"^\s*(?:private\s+)?\w+\??\s+({field})\s*;")
        dispose = re.search(rf"(?<![\w.])(?:this\.)?{field}\??\.Dispose(?:Async)?\(\s*\)", cleanup.code)
        if not declaration or not dispose or re.search(rf"\b\w+\??\s+{field}\s*[=;]", body.code + cleanup.code):
            continue
        calls = []
        for caller, entry in methods.items():
            # A local function or deferred delegate can contain an await without
            # running it when the enclosing method is entered.
            if re.search(r"=>|\b(?:async|delegate)\b", entry.code):
                continue
            call = re.search(rf"\bawait\s+(?:this\.)?{name}\(", entry.code)
            if (caller != name and call and not _GATE.search(entry.code)
                    and not re.search(r"\bif\s*\(\s*!?(?:this\.)?\w+\s*\)", entry.code)):
                calls.append(entry.line(call))
        if len(calls) >= 2:
            yield ([body.line(copy, 4), body.line(copy, 5), body.line(copy, 2), body.line(copy, 1),
                    cleanup.line(dispose), owner.line(declaration, 1), *calls],
                   f"Multiple callers await {name}. During CopyToAsync a second call could run "
                   f"{copy[1]} (disposes {field}) and replace {field} before the first rereads it.")


_SELECTION = re.compile(
    r"\bif\s+let\s+(\w+)\s*=\s*(?:self\.)?(\w+)\s*\{\s*"
    r"(\w+)\(([^()\n]*)\)\s*"
    r"(?:let\s+(\w+)\s*=\s*([\w.\[\]]+)\s*)?"
    r"(if\s+(?:[^{}\n]*,\s*)?let\s+(\w+)\s*=\s*([\w.\[\]]+)\.first\s*\{)\s*"
    r"((?:self\.)?(?:\w+\(\8\)|\2\s*=\s*\8\.\w+))\s*\}\s*\}\s*$")


def _empty(owner, methods):
    for body in methods.values():
        match = _SELECTION.search(body.code)
        if not match or not (helper := methods.get(match[3])):
            continue
        key, selection, _, args, alias, store, _, _, collection, update = match.groups()
        # An opaque helper call or property observer could clear the selection.
        declaration = _member(owner, rf"\bvar\s+({selection})\s*:\s*\w+\?[ \t]*$")
        if not declaration or re.search(rf"\b{selection}\s*=(?!=)|\bcount\s*(?:>|==|<=)\s*1\b|\w+\s*\(", helper.code):
            continue
        params = re.findall(r"(\w+)\s*:", helper.params)
        values = [arg.split(":")[-1].strip() for arg in args.split(",")]
        if len(params) != len(values) or key not in values:
            continue
        mapping = dict(zip(params, values))
        remove = re.search(r"([\w.\[\]]+)\.removeAll\s*\{\s*\$0\.(\w+)\s*==\s*(\w+)\s*\}", helper.code)
        if not remove or mapping.get(remove[3]) != key:
            continue
        # A bounds check on the outer collection is fine. A check of the
        # removed collection itself may guarantee a surviving item.
        if remove[1] in helper.code[:remove.start()]:
            continue
        actual = re.sub(r"\[(\w+)\]", lambda m: "[" + mapping.get(m[1], m[1]) + "]", remove[1])
        if actual != collection:
            continue
        if alias:
            storage = re.escape(store)
            if (not collection.startswith(alias + "[") or
                    not re.search(rf"\bvar\s+{alias}\s*=\s*{storage}\s*$", helper.code[:remove.start()], re.M) or
                    not re.fullmatch(rf"\s*{storage}\s*=\s*{alias}\s*", helper.code[remove.end():])):
                continue
        elif re.search(rf"\b(?:var|let)\s+{re.escape(collection.split('[')[0])}\b", helper.code):
            continue
        related = [body.line(match, n) for n in (7, 3, 10, 1)] + [helper.line(remove), owner.line(declaration, 1)]
        if "(" in update:
            setter = methods.get(update.removeprefix("self.").split("(")[0])
            if not setter or not (param := re.search(r"(\w+)\s*:", setter.params)):
                continue
            write = re.search(rf"\b{selection}\s*=\s*{param[1]}\.{remove[2]}\b", setter.code)
            if not write:
                continue
            related.append(setter.line(write))
        elif not update.endswith("." + remove[2]):
            continue
        yield (related, f"{match[3]} removes the selected {remove[2]} without clearing {selection}. "
               f"If this removes the last item, {collection}.first is nil and the selection update is skipped.")


def observations(path: str, lines: list[str], changed: set[int]) -> list[dict]:
    if not changed or not path.endswith((".cs", ".swift")):
        return []
    if path.endswith(".cs"):
        kind, check, prefix = "overlap", _overlap, r"(?:Task|ValueTask|void)"
    else:
        kind, check, prefix = "empty", _empty, "func"
    source = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', lambda m: " " + "\n" * m[0].count("\n"),
                    "\n".join(lines), flags=re.S)
    results = []
    for _, owner in _blocks(_Body("", source, 1), r"\b(?:class|struct)\s+(\w+)[^{};]*\{"):
        methods = list(_blocks(owner, rf"\b{prefix}\s+(\w+)\s*\((?P<params>[^()]*)\)\s*\{{", members=True))
        counts = Counter(name for name, _ in methods)
        unique = {name: body for name, body in methods if counts[name] == 1}
        for evidence, fact in check(owner, unique):
            anchor = next((n for n in evidence if n in changed), None)
            if anchor:
                results.append(dict(kind=kind, line=anchor, related=sorted(set(evidence) - {anchor}), fact=fact))
    return results
