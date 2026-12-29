"""Compile local suggestions and compare previously collected test results."""
import io
import time
import tokenize
from typing import Dict


class RepairVerifier:
    def verify_contents(self, files: Dict[str, str]) -> dict:
        started = time.monotonic()
        checks = []
        for path, content in files.items():
            if path.endswith(".py"):
                try:
                    compile(content, path, "exec")
                    checks.append({"name": "compile:%s" % path, "passed": True})
                    list(tokenize.generate_tokens(io.StringIO(content).readline))
                    checks.append({"name": "cst-tokenize:%s" % path, "passed": True})
                except SyntaxError as exc:
                    checks.append({
                        "name": "compile:%s" % path, "passed": False,
                        "detail": "%s:%s: %s" % (path, exc.lineno, exc.msg),
                    })
                except (tokenize.TokenError, IndentationError) as exc:
                    checks.append({
                        "name": "cst-tokenize:%s" % path, "passed": False,
                        "detail": str(exc)[:1000],
                    })
        return {
            "passed": all(item["passed"] for item in checks),
            "checks": checks,
            "duration_seconds": round(time.monotonic() - started, 4),
        }

    @staticmethod
    def compare(before: dict, after: dict) -> dict:
        before_tests = [
            item for item in before.get("checks", [])
            if item.get("name") == "repository-tests"
        ]
        after_tests = [
            item for item in after.get("checks", [])
            if item.get("name") == "repository-tests"
        ]
        passed = bool(
            before.get("passed") and after.get("passed")
            and before_tests and after_tests
            and all(item.get("passed") for item in after_tests)
        )
        return {
            "passed": passed,
            "baseline_passed": bool(before.get("passed")),
            "patched_passed": bool(after.get("passed")),
            "test_evidence_present": bool(before_tests and after_tests),
            "behavioral_regression_detected": bool(
                before.get("passed") and not after.get("passed")
            ),
        }
