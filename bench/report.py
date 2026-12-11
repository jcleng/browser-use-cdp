"""Turn benchmark results into the two artifacts: a text summary and markdown.

The markdown report is the answer to "which operations are supported and which
are not": a per-tool coverage matrix, a verdict table, and latency stats.
"""
from __future__ import annotations

import json
import statistics
from collections import OrderedDict, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import unsupported
from cases import CATEGORIES, CONTRACT, FAIL, PASS, SKIP, UNSUPPORTED, XFAIL, Case

VERDICT_ORDER = [PASS, CONTRACT, FAIL, XFAIL, UNSUPPORTED, SKIP]
VERDICT_BLURB = {
    PASS: "works as documented",
    CONTRACT: "refused with the documented error (expected)",
    FAIL: "expected to work and did not — regression",
    XFAIL: "known failure on this setup (tracked)",
    UNSUPPORTED: "no tool exposes this capability",
    SKIP: "not applicable on this browser/build",
}
STATUS_MARK = {PASS: "✅", CONTRACT: "✅", FAIL: "❌", XFAIL: "⚠️", UNSUPPORTED: "⛔", SKIP: "➖"}


def summarize(results: list[Case], live_tools: set[str],
              origin: str, server_info: dict, protocol: str | None) -> dict:
    counts = OrderedDict((verdict, 0) for verdict in VERDICT_ORDER)
    for case in results:
        counts[case.status] = counts.get(case.status, 0) + 1
    # Capabilities with no tool are verdicts too: report them in the counts so the
    # summary line agrees with the capability table below.
    counts[UNSUPPORTED] = len(unsupported.UNSUPPORTED)

    # Per-tool coverage: a tool is "covered" when at least one PASS case names it.
    tools = OrderedDict((name, {"name": name}) for name in sorted(live_tools))
    for case in results:
        if case.tool and case.tool in tools:
            tools[case.tool].setdefault("cases", []).append(case)
        elif case.tool:
            tools.setdefault(case.tool, {"name": case.tool, "cases": []}).setdefault("cases", []).append(case)
    for name, info in tools.items():
        cases = info.pop("cases", [])
        info["pass"] = sum(1 for c in cases if c.status == PASS)
        info["contract"] = sum(1 for c in cases if c.status == CONTRACT)
        info["fail"] = sum(1 for c in cases if c.status == FAIL)
        info["xfail"] = sum(1 for c in cases if c.status == XFAIL)
        info["case_names"] = [c.name for c in cases]
        info["status"] = _tool_status(info)

    failed = [c for c in results if c.status == FAIL]
    latencies = [c.elapsed_ms for c in results if c.status in (PASS, CONTRACT)]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "target": server_info,
        "protocol": protocol,
        "fixture_origin": origin,
        "counts": counts,
        "total": len(results) + len(unsupported.UNSUPPORTED),
        "failed_cases": [{"name": c.name, "category": c.category, "detail": c.detail} for c in failed],
        "cases": [_case_dict(c) for c in results],
        "tools": list(tools.values()),
        "latency": _latency_summary(results),
        "latency_mean_ms": round(statistics.mean(latencies), 1) if latencies else None,
        "unsupported": unsupported.UNSUPPORTED,
        "xfail": unsupported.XFAIL,
        "by_category": _by_category(results),
    }


def _case_dict(case: Case) -> dict:
    return {
        "name": case.name, "category": case.category, "tool": case.tool,
        "status": case.status, "description": case.description,
        "detail": case.detail, "elapsed_ms": round(case.elapsed_ms, 1),
    }


def _tool_status(info: dict) -> str:
    if info.get("fail"):
        return FAIL
    if info.get("pass", 0) + info.get("contract", 0) > 0:
        return PASS
    if info.get("xfail"):
        return XFAIL
    return SKIP


def _by_category(results: list[Case]) -> dict:
    grouped: dict[str, dict[str, int]] = OrderedDict((c, {}) for c in CATEGORIES)
    for case in results:
        bucket = grouped.setdefault(case.category, {})
        bucket[case.status] = bucket.get(case.status, 0) + 1
    return grouped


def _latency_summary(results: list[Case]) -> list[dict]:
    groups: dict[str, list[float]] = defaultdict(list)
    for case in results:
        groups[case.tool or "(client)"].append(case.elapsed_ms)
    rows = []
    for tool in sorted(groups):
        samples = groups[tool]
        samples_sorted = sorted(samples)
        p95 = samples_sorted[min(len(samples_sorted) - 1, int(len(samples_sorted) * 0.95))]
        rows.append({
            "tool": tool,
            "n": len(samples),
            "mean_ms": round(statistics.mean(samples), 1),
            "p95_ms": round(p95, 1),
            "max_ms": round(max(samples), 1),
        })
    return sorted(rows, key=lambda r: -r["mean_ms"])


# -- text ------------------------------------------------------------------

def render_text(report: dict) -> str:
    out: list[str] = []
    out.append(f"browser-use-cdp benchmark  {report['generated_at']}")
    out.append(f"server {report['target']} protocol={report['protocol']}")
    out.append(f"fixtures {report['fixture_origin']}")
    out.append("")
    out.append("verdicts      " + "  ".join(f"{v}={n}" for v, n in report["counts"].items()))
    means = report["latency_mean_ms"]
    out.append(f"mean command  {means} ms over {report['counts'].get(PASS, 0) + report['counts'].get(CONTRACT, 0)} passing calls")
    out.append("")
    out.append(f"{'tool':<26} {'status':<12} {'pass':>4} {'contract':>8} {'fail':>4}")
    for tool in report["tools"]:
        out.append(f"{tool['name']:<26} {STATUS_MARK.get(tool['status'], '?')} {tool['status']:<10} "
                   f"{tool.get('pass', 0):>4} {tool.get('contract', 0):>8} {tool.get('fail', 0):>4}")
    out.append("")
    grouped: dict[str, list[dict]] = OrderedDict((c, []) for c in CATEGORIES)
    for case in report["cases"]:
        grouped.setdefault(case["category"], []).append(case)
    for category, cases in grouped.items():
        if not cases:
            continue
        out.append(category)
        for case in cases:
            mark = STATUS_MARK.get(case["status"], "?")
            out.append(f"  {mark} {case['name']:<30} {case['elapsed_ms']:>7.0f} ms  {case['description']}")
            if case["status"] in (FAIL, XFAIL) and case["detail"]:
                for line in case["detail"].splitlines():
                    out.append(f"        {line}")
        out.append("")
    if report["counts"].get(UNSUPPORTED):
        out.append("unsupported capabilities (no tool):")
        for entry in report["unsupported"]:
            tool = entry.get("tool") or "no tool"
            out.append(f"  ⛔ {entry['capability']}")
            out.append(f"     via {tool}: {entry['reason']}")
        out.append("")
    if report["failed_cases"]:
        out.append(f"REGRESSIONS: {len(report['failed_cases'])} case(s) expected to work failed")
        for failed in report["failed_cases"]:
            out.append(f"  ❌ {failed['name']} ({failed['category']}): {failed['detail']}")
        out.append("")
    return "\n".join(out)


# -- markdown --------------------------------------------------------------

def render_markdown(report: dict) -> str:
    lines: list[str] = []
    lines.append("# browser_use_cdp benchmark report")
    lines.append("")
    lines.append(f"Generated {report['generated_at']} against `{report['target']}` "
                 f"(MCP protocol {report['protocol']}).")
    lines.append("")
    lines.append(f"Fixture origin: `{report['fixture_origin']}`. "
                 "All cases use local deterministic pages, so results are reproducible.")
    lines.append("")
    counts = report["counts"]
    lines.append("| verdict | count | meaning |")
    lines.append("|---|---:|---|")
    for verdict in VERDICT_ORDER:
        lines.append(f"| {STATUS_MARK[verdict]} {verdict} | {counts.get(verdict, 0)} | {VERDICT_BLURB[verdict]} |")
    lines.append("")
    lines.append(f"Mean command latency: **{report['latency_mean_ms']} ms** "
                 f"over {counts.get(PASS, 0) + counts.get(CONTRACT, 0)} passing calls.")
    lines.append("")

    lines.append("## Support matrix by tool")
    lines.append("")
    lines.append("| tool | verdict | pass | contract | fail |")
    lines.append("|---|---|---:|---:|---:|")
    for tool in report["tools"]:
        lines.append(f"| `{tool['name']}` | {STATUS_MARK.get(tool['status'], '?')} {tool['status']} "
                     f"| {tool.get('pass', 0)} | {tool.get('contract', 0)} | {tool.get('fail', 0)} |")
    lines.append("")

    lines.append("## Cases")
    lines.append("")
    grouped: dict[str, list[dict]] = OrderedDict((c, []) for c in CATEGORIES)
    for case in report["cases"]:
        grouped.setdefault(case["category"], []).append(case)
    for category, cases in grouped.items():
        if not cases:
            continue
        lines.append(f"### {category}")
        lines.append("")
        lines.append("| verdict | case | tool | ms | what it verifies |")
        lines.append("|---|---|---|---:|---|")
        for case in cases:
            tool = f"`{case['tool']}`" if case["tool"] else "—"
            lines.append(f"| {STATUS_MARK.get(case['status'], '?')} {case['status']} | `{case['name']}` "
                         f"| {tool} | {case['elapsed_ms']:.0f} | {case['description']} |")
        details = [c for c in cases if c["status"] in (FAIL, XFAIL, CONTRACT) and c["detail"]]
        if details:
            lines.append("")
            for case in details:
                lines.append(f"- **{case['name']}** — `{case['status']}`: {case['detail']}")
        lines.append("")

    lines.append("## Capabilities with no implementing tool")
    lines.append("")
    lines.append("| capability | current surface | why it is missing |")
    lines.append("|---|---|---|")
    for entry in report["unsupported"]:
        tool = f"`{entry['tool']}`" if entry.get("tool") else "—"
        lines.append(f"| {entry['capability']} | {tool} | {entry['reason']} |")
    lines.append("")

    if report.get("xfail"):
        lines.append("## Known failures tracked (xfail)")
        lines.append("")
        for entry in report["xfail"]:
            lines.append(f"- {entry['capability']} — `{entry.get('tool')}`: {entry['reason']}")
        lines.append("")

    lines.append("## Latency by tool")
    lines.append("")
    lines.append("| tool | calls | mean ms | p95 ms | max ms |")
    lines.append("|---|---:|---:|---:|---:|")
    for row in report["latency"]:
        lines.append(f"| `{row['tool']}` | {row['n']} | {row['mean_ms']} | {row['p95_ms']} | {row['max_ms']} |")
    lines.append("")

    if report["failed_cases"]:
        lines.append("## Regressions")
        lines.append("")
        for failed in report["failed_cases"]:
            lines.append(f"- ❌ `{failed['name']}` ({failed['category']}): {failed['detail']}")
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("Verdicts: pass = works as documented; contract = refused with the documented error; "
                 "fail = regression (exit code 1); xfail = known failure on this setup; "
                 "unsupported = no tool exposes it; skip = not applicable here.")
    lines.append("")
    return "\n".join(lines)


def save_report(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(report), encoding="utf-8")
    path.with_suffix(".json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
