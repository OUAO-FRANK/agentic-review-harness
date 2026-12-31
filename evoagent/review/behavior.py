"""Compare results for the same observed input. Location and behavior are separate facts."""
from collections import defaultdict

from ..diff_parser import HUNK_HEADER, file_header_path, iter_diff_lines
from .expressions import Unknown, apply_flow, js_result, python_result
from .references import SourceQueries


def _anchors(diff):
    changes = defaultdict(lambda: {"base": set(), "head": set()})
    for kind, line in iter_diff_lines(diff, strict=True):
        if kind == "old-file":
            old = file_header_path(line)
        elif kind == "new-file":
            new = file_header_path(line)
        elif kind == "hunk":
            header = HUNK_HEADER.match(line)
            left, right = int(header["old"]), int(header["new"])
        elif kind == "body":
            if line.startswith("-"):
                changes[old]["base"].add(left)
            if line.startswith("+"):
                changes[new]["head"].add(right)
            left += int(line.startswith((" ", "-")))
            right += int(line.startswith((" ", "+")))
    return changes


def decide(proof, claim=None):
    """A missing field, a self-citation or reversed outcomes never corroborate a claim."""
    def verdict(status, reason):
        return {"status": status, "reason": reason, "witness": proof}

    caller = proof.get("caller", {})
    if (not caller.get("line") or not caller.get("path")
            or caller.get("path") == proof.get("change", {}).get("path")):
        return verdict("needs-review", "independent-caller-required")
    if claim is not None and any(key not in claim or key not in proof or claim[key] != proof[key]
                                 for key in ("caller", "before", "after")):
        return verdict("needs-review", "claim-does-not-match-witness")
    blocker = proof.get("blocker")
    if blocker:
        if blocker.get("path") == caller["path"] and 0 < blocker.get("line", 0) < caller["line"]:
            return verdict("refuted", "caller-branch-not-taken")
        return verdict("needs-review", "unverified-guard")
    before, after = proof.get("before", {}), proof.get("after", {})
    if ("value" not in before or not before.get("sha") or not after.get("sha")
            or before["sha"] == after["sha"] or "args" not in proof):
        return verdict("needs-review", "both-results-required")
    if "expected" in proof and before["value"] != proof["expected"]:
        return verdict("needs-review", "baseline-already-failed")
    if after.get("error"):
        return verdict("confirmed", "new-exception")
    if "value" not in after or "expected" not in proof:
        return verdict("needs-review", "independent-assertion-required")
    if proof["expected"] != after["value"]:
        return verdict("confirmed", "assertion-no-longer-holds")
    return verdict("refuted", "assertion-still-holds")


def _compare(snapshot, path, name, anchor, old, new, call):
    location = {"path": call["path"], "line": call["line"], "import_line": call["import_line"],
                "sha": snapshot.head_sha, "side": "head"}
    proof = {"symbol": name, "change": anchor, "caller": location, "args": call["args"]}
    if call.get("consumer"):
        proof["consumer"] = dict(call["consumer"], sha=snapshot.head_sha, side="head")
    if call.get("flow"):
        proof["flow"] = call["flow"]
    if call.get("via"):
        proof["entry_args"] = call["entry_args"]
        proof["via"] = [dict(hop, sha=snapshot.head_sha, side="head") for hop in call["via"]]
    if call["blocker"]:
        proof["blocker"] = call["blocker"]
        return decide(proof)
    if "expected" in call:
        proof["expected"] = call["expected"]
    interpret = python_result if path.endswith(".py") else js_result
    try:
        for key, definition, sha in (("before", old, snapshot.anchor_sha), ("after", new, snapshot.head_sha)):
            result = interpret(definition, call["args"])
            if path.endswith(".py"):
                result = apply_flow(result, call)
            proof[key] = dict(result, sha=sha, path=path, side="base" if key == "before" else "head")
    except (Unknown, TypeError, RecursionError):
        return {"status": "needs-review", "reason": "unsupported-expression", "witness": proof}
    return decide(proof)


def inspect_change(snapshot, diff, *, limit=64):
    result = {"examined": [], "decisions": [], "queries": [], "gaps": [], "llm_calls": 0}
    if not snapshot.base or not snapshot.head or "source-mismatch" in snapshot.gaps:
        return result
    try:
        changes = _anchors(diff)
    except ValueError:
        result["gaps"].append("malformed-diff")
        return result
    before = SourceQueries(snapshot.base, limit)
    after = SourceQueries(snapshot.head, limit)
    decisions = result["decisions"]
    examined = defaultdict(set)
    for path, name in sorted(before.definitions.keys() | after.definitions.keys()):
        if path not in changes:
            continue
        anchor = None
        for side, index, sha in (("head", after, snapshot.head_sha), ("base", before, snapshot.anchor_sha)):
            spans = index.definitions.get((path, name), [])
            lines = [line for line in changes[path][side] if any(a <= line <= b for a, b, _ in spans)]
            if lines:
                anchor = {"side": side, "sha": sha, "path": path, "line": min(lines)}
                break
        if not anchor:
            continue
        candidate = f"{path}:{name}"
        before.limit = limit - len(after.cache)
        old = before.lookup(candidate, path, name, "definition")
        after.limit = limit - len(before.cache)
        new = after.lookup(candidate, path, name, "definition")
        if "exhausted" in (old["status"], new["status"]):
            break
        if (old["status"], new["status"]) != ("found", "found"):
            continue
        old_function = before.definitions[path, name][0][2]
        new_function = after.definitions[path, name][0][2]
        calls = after.lookup(candidate, path, name, "callers")
        if calls["status"] == "exhausted":
            break
        if not any(c["test"] for c in calls["items"]):
            after.lookup(candidate, path, name, "tests")
        baseline_calls = before.calls.get((path, name), ())
        if any(c.get("via") for c in calls["items"]):
            before.limit = limit - len(after.cache)
            baseline_calls = before.lookup(candidate, path, name, "callers")["items"]
        for call in calls["items"]:
            if len(decisions) >= 128:
                after.gaps.add("decision-limit")
                break
            caller = call["path"]
            sources = [caller, *(hop["path"] for hop in call.get("via", ()))]
            if call not in baseline_calls or any(snapshot.base.get(p) != snapshot.head.get(p) for p in sources):
                continue
            decision = _compare(snapshot, path, name, anchor, old_function, new_function, call)
            decision["candidate"] = f"{candidate}@{caller}:{call['line']}"
            decisions.append(decision)
            if decision["status"] != "needs-review":
                first, last, _ = before.definitions[path, name][0]
                examined[path].update(line for line in changes[path]["base"] if first <= line <= last)
    result["examined"] = sorted(path for path, lines in examined.items() if lines == changes[path]["base"])
    result["queries"] = [dict(q, side=side) for side, index in (("base", before), ("head", after))
                         for q in index.log]
    result["gaps"] = sorted(before.gaps | after.gaps)
    return result


def source_evidence(analysis, paths, limit=12):
    """Bounded review leads. Never include literal arguments, return values or file bodies."""
    def location(item):
        return {"path": item["path"], "line": item["line"]}

    facts = []
    for decision in analysis["decisions"]:
        proof = decision["witness"]
        if proof["change"]["path"] not in paths:
            continue
        item = {
            "symbol": proof["symbol"], "change": location(proof["change"]),
            "caller": location(proof["caller"]), "status": decision["status"],
            "reason": decision["reason"], "via": [location(hop) for hop in proof.get("via", ())],
        }
        for key in ("consumer", "blocker"):
            if key in proof:
                item[key] = location(proof[key])
        if error := proof.get("after", {}).get("error"):
            item["exception"] = error
        facts.append(item)
        if len(facts) == limit:
            break
    return facts


def confirmed_findings(result, snapshot):
    from ..models import Finding, Severity

    for decision in result["decisions"]:
        if decision["status"] != "confirmed":
            continue
        proof = decision["witness"]
        anchor, caller = proof["change"], proof["caller"]
        before, after = proof["before"], proof["after"]
        outcome = after.get("error") or "a result that fails the existing assertion"
        source = snapshot.head if anchor["side"] == "head" else snapshot.base
        line = source[anchor["path"]].splitlines()[anchor["line"]-1].strip()
        consumer = proof.get("consumer")
        consumed = f" The result is checked at {consumer['path']}:{consumer['line']}." if consumer else ""
        yield Finding(
            "BEHAVIOR-REGRESSION", Severity.HIGH,
            f"{proof['symbol']} now produces {outcome}",
            f"The unchanged caller at {caller['path']}:{caller['line']} supplies the same arguments. "
            f"The earlier implementation returned normally at {before['path']}:{before['line']}. "
            f"The new path produces {outcome} at {after['path']}:{after['line']}.{consumed}",
            anchor["path"], anchor["line"], line[:400],
            "Preserve the caller's expected result or update the caller and its contract together.",
            f"Add a regression case for the invocation at {caller['path']}:{caller['line']}.",
            confidence=1.0, source="behavior", call_chain=[caller, *proof.get("via", ()), after],
            evidence_refs=[{"tool": "behavior", "evidence_id": decision["candidate"],
                            "before": before, "after": after}],
            gate={"side": anchor["side"], "passed": True, "reason": decision["reason"]},
        )
