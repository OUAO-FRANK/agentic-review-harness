"""Isolated static replay worker. Parse untrusted text as data, never execute it."""
import ast
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    # -I -S intentionally leaves out the project, cwd, user packages and environment.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from expressions import python_result
else:
    from .expressions import python_result


def _function(text, symbol):
    module = ast.parse(text)
    compile(module, "<review-input>", "exec")
    target, = [item for item in module.body if isinstance(item, ast.FunctionDef) and item.name == symbol]
    # Keep the signature, name, module context and other functions immutable.
    body = target.body
    target.body = []
    context = ast.dump(module)
    target.body = body
    return target, context


def replay(base, original, patched, proofs):
    symbol = proofs[0]["symbol"]
    old, _ = _function(base, symbol)
    current, context = _function(original, symbol)
    changed, new_context = _function(patched, symbol)
    if context != new_context:
        return "outside-selected-function"
    for proof in proofs:
        args = proof["args"]
        baseline, broken, result = (python_result(fn, args) for fn in (old, current, changed))
        if not all(all(record.get(k) == v for k, v in actual.items())
                   for record, actual in [(proof["before"], baseline), (proof["after"], broken)]):
            return "inconsistent-evidence"
        if proof.get("preserve"):
            if ("value" not in broken or broken["value"] != proof["expected"]
                    or "value" not in result or type(result["value"]) is not type(broken["value"])
                    or result["value"] != broken["value"]):
                return "existing-contract-broken"
            continue
        if "value" not in baseline or ("value" in broken and broken["value"] == baseline["value"]):
            return "no-observed-regression"
        if ("value" not in result or type(result["value"]) is not type(baseline["value"])
                or result["value"] != baseline["value"]):
            return "behavior-not-restored"
    return ""


def check(base, original, patched, proofs):
    try:
        reason = replay(base, original, patched, proofs)
    except (ValueError, TypeError, KeyError, IndexError, SyntaxError, RecursionError, OverflowError):
        reason = "invalid-or-unsupported-program"
    return {"passed": not reason, "mode": "isolated-static", "reason": reason, "witnesses": len(proofs)}


if __name__ == "__main__":
    print(json.dumps(check(*json.load(sys.stdin.buffer))))
