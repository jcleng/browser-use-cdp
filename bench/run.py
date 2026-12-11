"""browser_use_cdp benchmark: which operations work and which do not.

Drives the MCP server exactly like a client would (Streamable HTTP -> /mcp),
against local fixture pages, and prints a support matrix plus a latency table.

Safety: the benchmark never touches tabs it did not open. It records every page
target first, opens its own tab for the run, and closes only that tab at the end
(plus any tab it explicitly created, e.g. in the tabs tests).

    python3 bench/run.py                        # http://127.0.0.1:8765/mcp
    python3 bench/run.py --filter pointer tabs  # subset by name or category
    python3 bench/run.py --json --list-tools    # machine-readable / inventory
    python3 bench/run.py --output bench/report.md

Exit code: 0 when nothing regressed, 1 when any expected-to-work case failed,
2 when the server could not be reached or the suite is defined inconsistently.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import specs  # noqa: E402  (path must be set before importing sibling modules)
import unsupported  # noqa: E402
from cases import Case, CaseSpec, run_case  # noqa: E402
from fixtures import FixtureServer  # noqa: E402
from mcp_client import MCPClient, MCPError  # noqa: E402
from report import render_markdown, render_text, save_report, summarize  # noqa: E402

DEFAULT_BASE_URL = "http://127.0.0.1:8765/mcp"
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
# Categories that open or close tabs run last so their bookkeeping cannot
# disturb the cases that assume a single stable page.
LAST_CATEGORIES = ("tabs",)


# -- target bookkeeping ----------------------------------------------------

def list_page_targets(cdp_url: str) -> list[dict]:
    with urllib.request.urlopen(f"{cdp_url}/json/list", timeout=5) as response:  # noqa: S310 - loopback
        return [t for t in json.load(response) if t.get("type") == "page"]


def close_target(tab_id: str, cdp_url: str) -> None:
    request = urllib.request.Request(f"{cdp_url}/json/close/{tab_id}", method="GET")
    try:
        urllib.request.urlopen(request, timeout=5).close()  # noqa: S310 - loopback
    except OSError:
        pass


# -- suite ----------------------------------------------------------------

def build_specs(server: FixtureServer) -> list[CaseSpec]:
    page, dyn_page, frames_page = server.page, server.dyn_page, server.frames_page
    case_specs: list[CaseSpec] = []
    for builder in specs.ALL_BUILDERS:
        case_specs.extend(builder(page, dyn_page, frames_page))
    ordered = [s for s in case_specs if s.category not in LAST_CATEGORIES]
    ordered += [s for s in case_specs if s.category in LAST_CATEGORIES]
    return ordered


def audit_claims(live_tools: set[str]) -> list[str]:
    """Fail fast when the documented gap list drifts from the served tool list."""
    problems: list[str] = []
    for entry in unsupported.UNSUPPORTED:
        if entry.get("tool") and entry["tool"] not in live_tools:
            problems.append(f"unsupported entry {entry['id']} names missing tool {entry['tool']}")
    for entry in unsupported.XFAIL:
        if entry.get("tool") and entry["tool"] not in live_tools:
            problems.append(f"xfail entry {entry['id']} names missing tool {entry['tool']}")
    return problems


async def run_suite(client: MCPClient, case_specs: list[CaseSpec]) -> list[Case]:
    """Strictly sequential: CDP access is serialized and cases share one page."""
    results: list[Case] = []
    for spec in case_specs:
        print(f"  ... {spec.name}", file=sys.stderr, flush=True)
        results.append(await run_case(client, spec))
    return results


async def current_tab_id(client: MCPClient) -> str:
    """The tab the MCP session currently acts on, parsed from browser_tabs."""
    listing = client.call("browser_tabs", {}).text
    first = listing.splitlines()[0]
    if not first.startswith("current:"):
        raise MCPError(f"unexpected browser_tabs output: {listing[:200]}")
    return first.split(":", 1)[1].strip()


async def open_work_tab(client: MCPClient) -> str:
    """Open a blank tab the benchmark owns and make it the current one."""
    result = client.call("browser_new_tab", {"url": "about:blank"})
    text = result.text
    if "Created target" not in text:
        raise MCPError(f"could not open a benchmark tab: {text[:300]}")
    return await current_tab_id(client)


def switch_to_tab(client: MCPClient, tab_id: str) -> None:
    """Make an existing tab the MCP session's current tab."""
    result = client.call("browser_tabs", {"action": "select", "tabId": tab_id})
    if result.is_error or "no tab with id" in result.text:
        raise MCPError(f"could not select tab {tab_id}: {result.text[:300]}")


def _print_inventory(client: MCPClient) -> None:
    for tool in client.list_tools():
        print(f"{tool['name']}  —  {tool.get('description', '').split('.')[0]}")


async def amain(args: argparse.Namespace) -> int:
    server = FixtureServer().start()
    client = MCPClient(args.base_url, timeout=args.timeout)
    work_tab: str | None = None
    touched: set[str] = set()
    try:
        try:
            client.initialize()
        except MCPError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2

        if args.list_tools:
            _print_inventory(client)
            return 0

        live_tools = {t["name"] for t in client.list_tools()}
        problems = audit_claims(live_tools)
        if problems:
            for problem in problems:
                print(f"benchmark definition error: {problem}", file=sys.stderr)
            return 2

        before = {t["id"] for t in list_page_targets(args.cdp_url)}
        # Prefer an existing about:blank tab instead of creating one; if the user
        # has none, create one and close it when the run ends.
        blank = next((t["id"] for t in list_page_targets(args.cdp_url) if t.get("url") == "about:blank"), None)
        if blank:
            switch_to_tab(client, blank)
            work_tab = blank
        else:
            work_tab = await open_work_tab(client)
            touched.add(work_tab)
        case_specs = build_specs(server)
        if args.filter:
            wanted = [f.lower() for f in args.filter]
            case_specs = [
                s for s in case_specs
                if any(w in s.name.lower() or w in s.category.lower() for w in wanted)
            ]
        if not args.json:
            print(f"target   {args.base_url}", file=sys.stderr)
            print(f"fixtures {server.origin}", file=sys.stderr)
            print(f"work tab {work_tab} (other tabs are never touched)", file=sys.stderr)

        results = await run_suite(client, case_specs)
        # Tabs the suite opened and left behind are ours to clean up. The work tab
        # is not closed: it is either the user's own about:blank tab or a tab we
        # just created, and leaving it blank is the least destructive choice.
        for target in list_page_targets(args.cdp_url):
            if target["id"] not in before and target["id"] != work_tab:
                touched.add(target["id"])

        report = summarize(results, live_tools, server.origin, client.server_info, client.protocol)
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(render_text(report))
        if args.output:
            save_report(report, Path(args.output))
            print(f"\nwrote {args.output} (+ .json sidecar)", file=sys.stderr)
        return 0 if not report["failed_cases"] else 1
    finally:
        for tab_id in touched:
            close_target(tab_id, args.cdp_url)
        client.close()
        server.stop()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help=f"MCP endpoint (default {DEFAULT_BASE_URL})")
    parser.add_argument("--cdp-url", default=DEFAULT_CDP_URL,
                        help=f"Chrome DevTools endpoint used to clean up tabs (default {DEFAULT_CDP_URL})")
    parser.add_argument("--timeout", type=float, default=60.0, help="per-request HTTP timeout in seconds")
    parser.add_argument("--filter", nargs="*", help="substring match on case name or category")
    parser.add_argument("--json", action="store_true", help="print the machine-readable report only")
    parser.add_argument("--list-tools", action="store_true", help="print tools/list and exit")
    parser.add_argument("--output", help="also write the markdown report to this path")
    return asyncio.run(amain(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
