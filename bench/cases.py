"""Case model and the assertion helpers the benchmark cases share.

A case is one tool invocation plus a verdict. Verdicts use a fixed vocabulary so
the report can answer the question this benchmark exists for: *which operations
are supported and which are not*.

  pass         expected to work, worked
  fail         expected to work, did not            (regression: exit code 1)
  contract     refused with a documented error      (expected, not a regression)
  unsupported  no tool exposes the capability       (feature gap, reported only)
  xfail        known broken on the target Chrome    (tracked, reported only)
  skip         not applicable on this browser/build (reported only)
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable

from mcp_client import MCPClient, MCPError, ToolResult

PASS, FAIL, CONTRACT, UNSUPPORTED, XFAIL, SKIP = (
    "pass", "fail", "contract", "unsupported", "xfail", "skip",
)
# Verdicts that never make a run fail. CONTRACT is a pass by construction; it is
# kept distinct so the report can show *why* an operation declined.
NON_REGRESSION = {PASS, CONTRACT, SKIP, XFAIL, UNSUPPORTED}

CATEGORIES = [
    "lifecycle",
    "navigation",
    "inspection",
    "pointer",
    "input",
    "select",
    "scroll",
    "wait",
    "frames",
    "eval",
    "capture",
    "cookies",
    "upload",
    "raw-cdp",
    "tabs",
]


@dataclass
class Case:
    name: str
    category: str
    # Human-readable statement of the capability under test, used in the report.
    description: str
    status: str
    detail: str = ""
    elapsed_ms: float = 0.0
    tool: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in NON_REGRESSION


# A case body: gets the live client and returns a detail line, or raises.
Body = Callable[[MCPClient], Any]


@dataclass
class CaseSpec:
    name: str
    category: str
    description: str
    body: Body
    tool: str | None = None
    timeout: float = 45.0
    # Reporting-only cases (feature gaps nobody can invoke) carry a fixed status
    # and are never executed.
    fixed_status: str | None = None


async def run_case(client: MCPClient, spec: CaseSpec) -> Case:
    started = asyncio.get_running_loop().time()

    def elapsed() -> float:
        return (asyncio.get_running_loop().time() - started) * 1000.0

    if spec.fixed_status:
        return Case(spec.name, spec.category, spec.description, spec.fixed_status, "", 0.0, spec.tool)
    try:
        detail = await asyncio.wait_for(spec.body(client), timeout=spec.timeout)
        return Case(spec.name, spec.category, spec.description, PASS,
                    "" if detail is None else str(detail), elapsed(), spec.tool)
    except asyncio.TimeoutError:
        return Case(spec.name, spec.category, spec.description, FAIL,
                    f"timed out after {spec.timeout:.0f}s (no CDP answer)", elapsed(), spec.tool)
    except ContractViolation as e:
        return Case(spec.name, spec.category, spec.description, CONTRACT, str(e), elapsed(), spec.tool)
    except (AssertionError, MCPError) as e:
        return Case(spec.name, spec.category, spec.description, FAIL, str(e), elapsed(), spec.tool)
    except Exception as e:  # noqa: BLE001 - any other failure is still a case result
        return Case(spec.name, spec.category, spec.description, FAIL,
                    f"{type(e).__name__}: {e}", elapsed(), spec.tool)


class ContractViolation(AssertionError):
    """The server refused an operation it documents as unsupported. Expected."""


# -- helpers used by case bodies ------------------------------------------

def require(condition: Any, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def require_error(call, *fragments: str) -> str:
    """Assert a call is refused and its error mentions every documented fragment.

    Tool exceptions arrive as JSON-RPC errors, which the client raises as
    MCPError; this helper turns that refusal into a CONTRACT verdict. A call
    that succeeds where it must be refused is a real FAIL.
    """
    try:
        result = call()
    except MCPError as e:
        for fragment in fragments:
            require(fragment.lower() in str(e).lower(),
                    f"refusal should mention {fragment!r}, got {str(e)[:400]!r}")
        return str(e).splitlines()[0][:180]
    raise ContractViolation(
        f"expected a refusal mentioning {fragments}, but the call returned: {result.text[:300]!r}")


def require_text(result: ToolResult, *needles: str) -> str:
    """Assert the tool answered and every needle appears in its text body."""
    require(not result.is_error, f"tool reported isError: {result.text[:400]}")
    for needle in needles:
        require(needle in result.text, f"expected {needle!r} in result, got {result.text[:400]!r}")
    return result.text


def expect_contract_error(result: ToolResult, *fragments: str) -> str:
    """Assert the tool declined with the documented message and nothing else.

    Tool exceptions arrive as JSON-RPC errors (the MCP client raises MCPError with
    the message), so a request that should succeed but errored fails the case;
    a request that must be refused has to mention every documented fragment.
    """
    for fragment in fragments:
        require(fragment in result.text,
                f"refusal should mention {fragment!r}, got {result.text[:400]!r}")
    return result.text


def expect_json(result: ToolResult) -> Any:
    require(not result.is_error, f"tool reported isError: {result.text[:400]}")
    return result.json()


def find_element(snapshot: dict, *, frame: str | None = None, **match: str) -> dict:
    """Return the first element whose string fields contain every matcher value.

    Snapshots carry ref, role, name and sometimes type/value/options/href; they
    do not carry the DOM id. Match on what the snapshot actually exposes (role,
    name, href, ...), not on ids.

    Elements inside a cross-origin frame carry a `frame` alias and a ref prefixed
    with it (f1e3). Passing frame="f" matches those; frame="f1"/"f2" picks one.
    """
    elements = snapshot.get("elements") or []
    for element in elements:
        alias = element.get("frame")
        if frame is None and alias:
            continue
        if frame is not None and not (alias or "").startswith(frame):
            continue
        haystack = {key: str(value) for key, value in element.items() if isinstance(value, (str, int, float))}
        if all(match[key].lower() in haystack.get(key, "").lower() for key in match):
            return element
    preview = [(e.get("ref"), e.get("role"), e.get("name"), e.get("frame")) for e in elements][:50]
    raise AssertionError(
        f"no element matching {match} in snapshot of {snapshot.get('url')}; got {preview}")


def find_ref(snapshot: dict, *, frame: str | None = None, **match: str) -> str:
    return find_element(snapshot, frame=frame, **match)["ref"]


async def snapshot_of(client: MCPClient, tab_id: str | None = None) -> dict:
    args = {"tabId": tab_id} if tab_id else {}
    return expect_json(client.call("browser_snapshot", args))


async def evaluate(client: MCPClient, expression_js: str) -> Any:
    """browser_evaluate wraps the expression in an async arrow and JSON-encodes it."""
    return expect_json(client.call("browser_evaluate", {"function": expression_js}))


async def wait_until(client: MCPClient, js_condition: str, timeout_ms: int = 5000) -> None:
    """Poll a JS predicate until it is true; keeps cases independent of sleeps."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000.0
    last = None
    while loop.time() < deadline:
        last = await evaluate(client, js_condition)
        if last:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"condition {js_condition!r} stayed false for {timeout_ms}ms (last={last!r})")
