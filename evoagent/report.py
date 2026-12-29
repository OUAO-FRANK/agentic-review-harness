from typing import Any, Dict


def to_markdown(report: Dict[str, Any]) -> str:
    title = "# DiffLedger PR Review"
    if report.get("pull_request") is not None:
        title += " — #%s" % report["pull_request"]
    lines = [
        title,
        "",
        "**Repository:** `%s`  " % report.get("repository", ""),
        "**Risk:** `%s`  " % report.get("risk", "unknown"),
        "**Reviewer:** `%s`" % report.get("reviewer", "unknown"),
        "",
        report.get("summary", ""),
        "",
    ]
    run_mode = report.get("run_mode") or {}
    execution = report.get("execution") or {}
    if scope := execution.get("coverage"):
        lines.extend(["## Review coverage", "",
                      f"{scope['reviewed']}/{scope['total']} files reviewed · {scope['status']}", ""])
        for row in scope["files"]:
            if row["status"] != "reviewed":
                lines.append(f"- `{row.get('path', 'unknown')}` — {row['reason']}")
        lines.extend(f"- {reason}" for reason in scope["reasons"])
        lines.append("")
    def quantity(key):
        value = execution.get(key)
        return str(value) if value is not None else "unknown"

    def money(key):
        if execution.get("llm_calls") == 0:
            return "no model calls"
        value = execution.get(key)
        return f"${value:.8f}" if value is not None else "unknown"

    if run_mode:
        lines.extend([
            "## Execution facts",
            "",
            f"- Requested mode {run_mode.get('requested', 'unknown')}, effective {run_mode.get('effective', 'unknown')}",
            f"- {execution.get('llm_calls', 0)} model calls and {execution.get('tool_calls', 0)} tool calls",
            f"- Total tokens {quantity('total_tokens')}",
            f"- Estimated spend {money('estimated_cost_usd')}, provider reported {money('reported_cost_usd')}",
            f"- Duration {quantity('duration_ms')} ms",
            "",
        ])
        if run_mode.get("fallback_reason"):
            lines.extend(["> %s" % run_mode["fallback_reason"], ""])
        context = execution.get("context_management") or {}
        if context:
            memory = context.get("memory_recall") or {}
            lines[-1:-1] = [
                "- Context compression: `%s` view(s), estimated reduction `%.1f%%`; "
                "recalled memories `%s`" % (
                    context.get("compression_calls", 0),
                    max(0.0, float(context.get("estimated_reduction_ratio", 0) or 0) * 100),
                    memory.get("recalled", 0),
                )
            ]
    collaboration = report.get("collaboration") or {}
    scope = collaboration.get("review_scope")
    if scope:
        lines.extend([
            "## Review scope",
            "",
            "- Range: `%s…%s` (%s)" % (
                scope["anchor_sha"][:12], scope["head_sha"][:12], scope["mode"],
            ),
            "- Reason: `%s`" % scope["reason"],
            "",
        ])
    if collaboration and run_mode.get("effective") == "agentic" and execution.get("llm_calls", 0):
        lines.extend([
            "## LLM Agent collaboration",
            "",
            "- Protocol: `%s`" % collaboration.get("protocol", "unknown"),
            "- Actual roles: `%s`" % ", ".join(collaboration.get("roles") or []),
            "- Candidate findings: `%s`; critic decisions: `%s`" % (
                collaboration.get("candidate_findings", 0),
                len(collaboration.get("critic_decisions") or []),
            ),
            "",
        ])
    findings = report.get("findings", [])
    if not findings:
        if (execution.get("coverage") or {}).get("status") in ("partial", "excluded"):
            lines.append("No confirmed findings. Review coverage is incomplete.")
        else:
            lines.append("✅ No actionable issue detected in the added lines.")
        return "\n".join(lines) + "\n"
    lines.extend(["## Findings", ""])
    icons = {"critical": "🚨", "high": "🔴", "medium": "🟠", "low": "🟡"}
    for index, item in enumerate(findings, 1):
        severity = item.get("severity", "medium")
        lines.extend(
            [
                "### %d. %s %s" % (index, icons.get(severity, "•"), item.get("title", "Finding")),
                "",
                "`%s:%s` · **%s** · `%s`" % (
                    item.get("path", ""), item.get("line", 0), severity.upper(), item.get("rule_id", "")),
                "",
                item.get("explanation", ""),
                "",
                "**Evidence**",
                "",
                "```text",
                item.get("evidence", ""),
                "```",
                "",
                "**Evidence references:** %s" % (
                    ", ".join(
                        "`%s`" % ref.get("evidence_id", "")
                        for ref in item.get("evidence_refs", []) if ref.get("evidence_id")
                    ) or "none"
                ),
                "",
                "**Suggested fix:** %s" % item.get("fix", ""),
                "",
                "**Suggested test:** %s" % item.get("test", ""),
                "",
            ]
        )
    return "\n".join(lines) + "\n"
