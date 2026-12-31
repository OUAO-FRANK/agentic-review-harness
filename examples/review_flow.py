"""Trace one regression across three in-memory files with no network or model."""
from difflib import unified_diff

from evoagent.review.behavior import inspect_change
from evoagent.review.snapshot import Snapshot


def main():
    path = "shop/pricing.py"
    old = "def price(n):\n    return n + 1\n"
    new = "def price(n):\n    return n - 1\n"
    unchanged = {
        "shop/invoice.py": (
            "from .pricing import price\n"
            "def total(n):\n"
            "    unit = price(n)\n"
            "    return unit * 2\n"
        ),
        "shop/test_invoice.py": (
            "from .invoice import total\n"
            "def test_total():\n"
            "    actual = total(3)\n"
            "    assert actual == 8\n"
        ),
    }
    snapshot = Snapshot("git", "a"*40, "b"*40, {**unchanged, path: old}, {**unchanged, path: new}, ())
    diff = "".join(unified_diff(old.splitlines(True), new.splitlines(True), "a/"+path, "b/"+path))
    result = inspect_change(snapshot, diff)
    decision, = result["decisions"]
    proof = decision["witness"]
    route = [proof["caller"], *proof["via"], proof["change"]]
    print(" -> ".join(f"{step['path']}:{step['line']}" for step in route))
    consumer = proof["consumer"]
    print(f"assertion at {consumer['path']}:{consumer['line']}")
    print(f"expected={proof['expected']} before={proof['before']['value']} after={proof['after']['value']}")
    print(decision["status"], decision["reason"])


if __name__ == "__main__":
    main()
