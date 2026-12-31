"""Deterministic finding and release gates shared by all run modes."""
import ast
import hashlib
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from itertools import chain
from textwrap import dedent
from typing import Any, Dict, Iterable, List

from .diff_parser import ParsedDiff, parse_hunks
from .models import Finding, Severity
from .review.falsifier import EvidenceFalsifier


def _patch_sources(paths, diff, locations):
    """Reconstruct each hunk's new side, keeping the original line coordinates."""
    if diff:
        for hunk in parse_hunks(diff):
            if hunk.path in paths:
                lines = (row[1:] for row in hunk.lines if row.startswith((" ", "+")))
                yield hunk.path, hunk.new_start, "\n".join(lines)
        return

    # Direct gate callers may only have ParsedDiff. Never join across an omitted line.
    for path, line in locations:
        if path not in paths or (path, line - 1) in locations:
            continue
        rows = []
        while (path, line + len(rows)) in locations:
            rows.append(locations[path, line + len(rows)])
        yield path, line, "\n".join(rows)


def _python_trees(paths, locations, diff, sources):
    """Prefer the actual head file over a potentially incomplete patch fragment."""
    available = paths.intersection(sources)
    fragments = _patch_sources(paths - available, diff, locations) if paths - available else ()
    whole_files = ((path, 1, sources[path]) for path in available)
    for path, start, text in chain(whole_files, fragments):
        if path not in available:
            text = dedent(text)
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            # An incomplete fragment cannot prove a high-risk finding on its own.
            continue
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        yield path, start, lines, tree


def _python_calls(paths, locations, diff, sources):
    """Index actual calls, excluding lookalikes in comments, literals and declarations."""
    calls = defaultdict(set)
    for path, start, lines, tree in _python_trees(paths, locations, diff, sources):
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = node.func
            offset = (target.end_lineno or target.lineno) - 1
            line = start + offset
            changed = locations.get((path, line))
            if changed is None or changed.strip() != lines[offset].strip():
                continue
            # AST columns are UTF-8 byte offsets. Drop the indentation removed from the quote.
            indent = len(lines[offset]) - len(lines[offset].lstrip())
            end = target.end_col_offset - indent
            if isinstance(target, ast.Attribute):
                calls[path, line, target.attr].add(end)
                parts = []
                while isinstance(target, ast.Attribute):
                    parts.append(target.attr)
                    target = target.value
                if isinstance(target, ast.Name):
                    calls[path, line, ".".join([target.id, *reversed(parts)])].add(end)
            elif isinstance(target, ast.Name):
                calls[path, line, target.id].add(end)
    return calls


def scanner_matches(findings, parsed, diff, sources):
    """A generic AST node on a line does not corroborate the scanner's specific rule."""
    from .reviewer import HARDCODED_SECRET

    paths = {f.path for f in findings if f.path.endswith(".py") and f.severity in {Severity.HIGH, Severity.CRITICAL}}
    matches = set()
    locations = {(row.path, row.line): row.content for row in parsed.added_lines}
    for path, start, _, tree in _python_trees(paths, locations, diff, sources or {}):
        for node in ast.walk(tree):
            rule = None
            if isinstance(node, ast.Call):
                name = node.func
                if isinstance(name, ast.Name) and name.id in {"eval", "exec"}:
                    rule = "SEC-EVAL"
                elif (isinstance(name, ast.Attribute) and name.attr in {"execute", "query"} and node.args
                      and isinstance(node.args[0], (ast.JoinedStr, ast.BinOp))):
                    rule = "SEC-SQL-CONCAT"
                elif isinstance(name, ast.Name) and name.id == "open" and node.args:
                    match node.args[0]:
                        case ast.BinOp(ast.Name("base"), ast.Div(), ast.Name("user_path")):
                            rule = "SEC-PATH-TRAVERSAL"
                elif (isinstance(name, ast.Attribute) and name.attr == "load"
                      and isinstance(name.value, ast.Name) and name.value.id == "yaml"
                      and len(node.args) == 1 and not node.keywords):
                    rule = "SEC-YAML-LOAD"
                function = name.id if isinstance(name, ast.Name) else getattr(name, "attr", "")
                if function in {"run", "Popen", "call", "check_call", "check_output"}:
                    for keyword in node.keywords:
                        if (keyword.arg == "shell" and isinstance(keyword.value, ast.Constant)
                                and keyword.value.value is True):
                            matches.add((path, start + keyword.lineno - 1, "SEC-SUBPROCESS-SHELL"))
            elif (isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                  and isinstance(node.value.value, str) and len(node.value.value) >= 4
                  and any(isinstance(t, ast.Name) and HARDCODED_SECRET.match(f"{t.id}={node.value.value!r}")
                          for t in node.targets)):
                rule = "SEC-HARDCODED-SECRET"
            if rule:
                matches.add((path, start + node.lineno - 1, rule))
    return matches


def attach_scanner_evidence(
    findings: List[Finding], parsed: ParsedDiff, diff, sources, *, ledger=None,
) -> int:
    matches = scanner_matches(findings, parsed, diff, sources)
    scans = 0
    for finding in findings:
        if finding.severity not in {Severity.CRITICAL, Severity.HIGH} or not finding.path.endswith(".py"):
            continue
        started = time.monotonic()
        supported = (finding.path, finding.line, finding.rule_id) in matches
        payload = {
            "path": finding.path, "line": finding.line,
            "rule_id": finding.rule_id, "matched_rule": supported,
        }
        if ledger is not None:
            ledger.record_tool(
                "agentic-scanner", "diff-ast-analyze",
                {"path": finding.path, "line": finding.line}, supported,
                int((time.monotonic() - started) * 1000), payload,
                "" if supported else "no matching AST evidence",
            )
        scans += 1
        if supported:
            rendered = json.dumps(payload, sort_keys=True)
            finding.evidence_refs.append({
                "evidence_id": "diff-ast:%s" % hashlib.sha256(
                    rendered.encode("utf-8")
                ).hexdigest()[:16],
                "tool": "diff-ast-analyze", **payload,
            })
    return scans


def _quotes_callee(evidence, source, symbol, ends):
    """The excerpt itself must include the called name, even when a line repeats it."""
    quote = evidence.strip().partition("\n")[0].strip().encode()
    line = source.strip().encode()
    width = len(symbol.rsplit(".", 1)[-1].encode())
    if len(quote) < width:
        return False
    # Limit each search to occurrences covering the whole terminal identifier.
    for end in ends:
        first = max(0, end - len(quote))
        last = end - width
        if line.find(quote, first, last + len(quote)) != -1:
            return True
    return False


def _anchored_chain(finding, locations, python_calls):
    """Only count call sites whose claimed symbols are visible in the patch."""
    anchored = False
    for entry in finding.call_chain:
        if not isinstance(entry, dict):
            return False
        path, line, symbol = entry.get("path"), entry.get("line"), entry.get("symbol")
        if not isinstance(path, str) or type(line) is not int or not isinstance(symbol, str):
            return False
        if not all(part.isidentifier() for part in symbol.split(".")):
            return False
        anchor = (path, line) == (finding.path, finding.line)
        source = locations.get((path, line), "")
        if path.lower().endswith((".py", ".pyi")):
            ends = python_calls.get((path, line, symbol))
            if not ends or (anchor and not _quotes_callee(finding.evidence, source, symbol, ends)):
                return False
        elif not re.search(r"(?<!\w)" + re.escape(symbol) + r"\s*\(", source):
            return False
        anchored |= anchor
    return anchored


@dataclass
class GateResult:
    accepted: List[Finding]
    rejected: List[Dict[str, Any]]
    checks: Dict[str, Any]


class FindingGate:
    STRONG_EVIDENCE_TOOLS = {
        "ast_analyze", "symbol", "semgrep", "bandit", "eslint", "typecheck", "diff-ast-analyze",
    }

    def __init__(self, minimum_confidence: float = 0.55):
        self.minimum_confidence = minimum_confidence

    def apply(
        self, findings: Iterable[Finding], parsed: ParsedDiff, *, verification=None, diff="", sources=None,
    ) -> GateResult:
        findings = list(findings)
        if verification is None:
            verification = EvidenceFalsifier().verify_many(findings, parsed)
        valid_locations = {(item.path, item.line): item.content for item in parsed.added_lines}
        python_paths = {
            path for finding in findings if finding.severity in {Severity.CRITICAL, Severity.HIGH}
            for site in finding.call_chain if isinstance(site, dict)
            if isinstance(path := site.get("path"), str) and path.lower().endswith((".py", ".pyi"))
        }
        python_calls = _python_calls(python_paths.intersection(parsed.files), valid_locations, diff, sources or {})
        accepted, rejected = [], []
        counters = {"format": 0, "evidence": 0, "confidence": 0, "release": 0}
        for finding, verdict in zip(findings, verification, strict=True):
            reasons = []
            location = (finding.path, finding.line)
            if (
                location not in valid_locations or not finding.rule_id.strip()
                or not finding.title.strip() or not finding.explanation.strip()
            ):
                reasons.append("format gate: invalid location or required field")
                counters["format"] += 1

            exact_line = verdict.status == "CONFIRMED"
            refs = [item for item in finding.evidence_refs if isinstance(item, dict)]
            valid_refs = [item for item in refs if item.get("evidence_id") and item.get("tool")]
            strong_refs = [
                item for item in valid_refs
                if str(item.get("tool")) in self.STRONG_EVIDENCE_TOOLS
                and (item.get("path"), item.get("line")) == location
                and item.get("rule_id", finding.rule_id) == finding.rule_id
            ]
            if not exact_line:
                reasons.append("falsifier: " + verdict.reason)
                counters["evidence"] += 1
            elif finding.severity in {Severity.CRITICAL, Severity.HIGH} and not (
                strong_refs or _anchored_chain(finding, valid_locations, python_calls)
            ):
                reasons.append(
                    "evidence gate: high-risk finding requires AST/scanner/call-chain evidence"
                )
                counters["evidence"] += 1
            if finding.confidence < self.minimum_confidence:
                reasons.append("confidence gate: score below %.2f" % self.minimum_confidence)
                counters["confidence"] += 1
            if finding.severity in {Severity.CRITICAL, Severity.HIGH} and (
                not finding.fix.strip() or not finding.test.strip()
            ):
                reasons.append("release gate: high-risk finding lacks fix or test guidance")
                counters["release"] += 1

            finding.gate = {
                "passed": not reasons, "reasons": reasons,
                "exact_location_evidence": exact_line,
                "strong_evidence_count": len(strong_refs),
            }
            if reasons:
                rejected.append({
                    "rule_id": finding.rule_id, "path": finding.path,
                    "line": finding.line, "reasons": reasons,
                })
            else:
                accepted.append(finding)
        return GateResult(
            accepted, rejected,
            {
                "format": {"rejected": counters["format"]},
                "evidence": {"rejected": counters["evidence"]},
                "confidence": {
                    "minimum": self.minimum_confidence,
                    "rejected": counters["confidence"],
                },
                "release": {"rejected": counters["release"]},
                "accepted": len(accepted), "rejected": len(rejected),
            },
        )
