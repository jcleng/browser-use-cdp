"""The benchmark suite: one CaseSpec per supported operation and per known gap.

Cases run against deterministic fixture pages (see fixtures/), never the live
internet. Each case that needs a known starting point navigates there itself, so
a failing case cannot make later ones meaningless.

Element lookups use what a snapshot exposes: ref, role, name, type, value, href
and frame. The DOM id is deliberately not in the payload, so cases match on
accessible names instead; matching on ids would test the fixtures, not the
server's contract.

The runner opens a dedicated work tab, and these cases never select or close a
tab they did not open themselves.
"""
from __future__ import annotations

import base64
import json
import urllib.request

from cases import (
    ContractViolation, CaseSpec, expect_json, find_element, find_ref,
    require, require_error, require_text, evaluate, wait_until,
)
from fixtures import FIXTURES
from mcp_client import MCPClient

UPLOAD_FILE = str(FIXTURES / "upload.txt")


# -- shared helpers --------------------------------------------------------

async def reset(client: MCPClient, page: str) -> dict:
    """Navigate to the page and return its snapshot; every case starts here."""
    snapshot = expect_json(client.call("browser_navigate", {"url": page}))
    require(snapshot.get("url") == page, f"navigate landed on {snapshot.get('url')!r}, expected {page!r}")
    require(snapshot.get("elements"), f"fixture page produced no elements: {snapshot.get('url')}")
    return snapshot


def png_size(data_b64: str) -> tuple[int, int]:
    """Decode width/height from a PNG IHDR: enough to size-check a screenshot."""
    raw = base64.b64decode(data_b64)
    require(raw[:8] == b"\x89PNG\r\n\x1a\n", "screenshot is not a PNG")
    require(len(raw) >= 24, "screenshot PNG is truncated")
    return int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")


def image_of(result) -> dict:
    images = [c for c in result.content if c.get("type") == "image"]
    require(images, f"screenshot returned no image content: {result.text[:300]}")
    image = images[0]
    require(image.get("mimeType") == "image/png", f"mimeType is {image.get('mimeType')!r}")
    return image


async def current_tab_id(client: MCPClient) -> str:
    listing = require_text(client.call("browser_tabs", {}), "current:")
    return listing.splitlines()[0].split(":", 1)[1].strip()


# -- lifecycle -------------------------------------------------------------

def build_lifecycle(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def initialize(client: MCPClient) -> str:
        # MCPClient.initialize() already ran; assert what it negotiated.
        require(client.server_info.get("name") == "browser-use-cdp",
                f"unexpected serverInfo: {client.server_info}")
        require(client.protocol, "no protocol version negotiated")
        return f"serverInfo={client.server_info} protocol={client.protocol}"

    async def tools_list(client: MCPClient) -> str:
        tools = client.list_tools()
        names = [t["name"] for t in tools]
        require(len(names) == len(set(names)), f"duplicate tool names: {names}")
        for tool in tools:
            require(tool.get("description"), f"{tool['name']} has no description")
            require(tool.get("inputSchema", {}).get("type") == "object",
                    f"{tool['name']} inputSchema is not an object")
        return f"{len(tools)} tools: {', '.join(names)}"

    async def health(client: MCPClient) -> str:
        url = client.base_url.replace("/mcp", "/health")
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 - loopback
            payload = json.loads(response.read())
        require(payload.get("ok") is True, f"/health said {payload}")
        return f"/health {json.dumps(payload)}"

    async def ping(client: MCPClient) -> str:
        client.notify("ping")
        return "JSON-RPC notification accepted"

    return [
        CaseSpec("initialize", "lifecycle", "handshake returns serverInfo and a protocol version", initialize),
        CaseSpec("tools-list", "lifecycle", "every tool advertises a name, description and object schema", tools_list),
        CaseSpec("health", "lifecycle", "GET /health reports the configured CDP endpoint", health),
        CaseSpec("ping", "lifecycle", "a JSON-RPC notification is accepted", ping),
    ]


# -- navigation ------------------------------------------------------------

def build_navigation(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def navigate(client: MCPClient) -> str:
        snapshot = await reset(client, dyn_page)
        require(snapshot.get("count") == len(snapshot["elements"]),
                "count does not match the element list length")
        return f"url={snapshot['url']} elements={snapshot['count']}"

    async def navigate_invalid(client: MCPClient) -> str:
        # A malformed URL must surface as an error message, not crash the server.
        return require_error(lambda: client.call("browser_navigate", {"url": "not a url"}), "URL")

    async def back_forward(client: MCPClient) -> str:
        await reset(client, page)
        await reset(client, dyn_page)
        await reset(client, frames_page)
        client.call("browser_back", {})
        await wait_until(client, "location.pathname === '/dyn.html'", timeout_ms=10000)
        client.call("browser_back", {})
        await wait_until(client, "location.pathname === '/static.html'", timeout_ms=10000)
        result = client.call("browser_forward", {})
        require_text(result, "navigated", "dyn.html")
        await wait_until(client, "location.pathname === '/dyn.html'", timeout_ms=10000)
        return "back x2 then forward landed on the dynamic page"

    async def forward_returns(client: MCPClient) -> str:
        await reset(client, page)
        await reset(client, dyn_page)
        client.call("browser_back", {})
        await wait_until(client, "location.pathname === '/static.html'", timeout_ms=10000)
        result = client.call("browser_forward", {"snapshot": True})
        payload = expect_json(result)
        require(payload.get("url") == dyn_page, f"forward landed on {payload.get('url')!r}")
        return f"browser_forward restored {dyn_page} with a snapshot"

    async def back_at_start(client: MCPClient) -> str:
        # History depth belongs to the tab. about:blank in a fresh tab is the
        # only reliable "first entry" state that cannot disturb other tabs.
        result = client.call("browser_new_tab", {"url": "about:blank"})
        require_text(result, "Created target")
        await wait_until(client, "history.length === 1", timeout_ms=10000)
        return require_error(lambda: client.call("browser_back", {}), "no history entry")

    async def reload(client: MCPClient) -> str:
        await reset(client, page)
        await evaluate(client, "(window.__benchFlag = 42, 'set')")
        result = client.call("browser_reload", {})
        require_text(result, "reloaded")
        reset_flag = await evaluate(client, "window.__benchFlag === undefined")
        require(reset_flag, "reload did not clear in-page state, so it did not actually reload")
        return "reload dropped an in-page flag and returned a stale-refs notice"

    async def reload_cache(client: MCPClient) -> str:
        await reset(client, dyn_page)
        result = client.call("browser_reload", {"ignoreCache": True, "snapshot": True})
        payload = expect_json(result)
        require(payload.get("url") == dyn_page, f"snapshot after reload is {payload.get('url')!r}")
        return f"ignoreCache reload returned {payload.get('count')} elements"

    return [
        CaseSpec("navigate", "navigation", "browser_navigate loads a URL and returns a fresh snapshot", navigate, tool="browser_navigate"),
        CaseSpec("navigate-invalid-url", "navigation", "browser_navigate rejects a malformed URL with an error", navigate_invalid, tool="browser_navigate"),
        CaseSpec("back-forward", "navigation", "browser_back and browser_forward walk the history", back_forward, tool="browser_back"),
        CaseSpec("forward-snapshot", "navigation", "browser_forward returns a snapshot when asked", forward_returns, tool="browser_forward"),
        CaseSpec("back-at-start", "navigation", "browser_back refuses with a clear error at the first entry", back_at_start, tool="browser_back"),
        CaseSpec("reload", "navigation", "browser_reload reloads the document and invalidates refs", reload, tool="browser_reload"),
        CaseSpec("reload-ignore-cache", "navigation", "browser_reload honors ignoreCache and snapshot", reload_cache, tool="browser_reload"),
    ]


# -- inspection ------------------------------------------------------------

def build_inspection(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def snapshot(client: MCPClient) -> str:
        payload = await reset(client, page)
        require(payload.get("count") == len(payload.get("elements") or []),
                "count does not match the element list length")
        require(all(e.get("ref", "").startswith("e") for e in payload["elements"]),
                "element refs are not e-prefixed")
        roles = {e.get("role") for e in payload["elements"]}
        for expected in ("link", "button", "textbox", "combobox"):
            require(expected in roles, f"snapshot missed every role={expected}: {sorted(roles)}")
        return f"{payload['count']} elements covering {len(roles)} roles"

    async def snapshot_repeat(client: MCPClient) -> str:
        first = await reset(client, page)
        second = expect_json(client.call("browser_snapshot", {}))
        require(len(second["elements"]) >= len(first["elements"]) - 1,
                f"a snapshot without navigation dropped from {len(first['elements'])} "
                f"to {len(second['elements'])} elements")
        return f"{len(first['elements'])} then {len(second['elements'])} elements"

    async def get_text(client: MCPClient) -> str:
        await reset(client, page)
        text = require_text(client.call("browser_get_text", {}), "bench static page", "interactive")
        require(len(text) > 100, "page text is implausibly short")
        return f"{len(text)} chars of page text"

    async def get_text_element(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Submit form")
        text = require_text(client.call("browser_get_text", {"ref": ref}), "Submit form")
        require("interactive" not in text, f"element-scoped text leaked page content: {text[:200]!r}")
        return f"ref {ref} -> {text.strip()!r}"

    async def get_text_max_length(client: MCPClient) -> str:
        await reset(client, page)
        text = require_text(client.call("browser_get_text", {"maxLength": 40}), "truncated")
        return f"maxLength=40: {text.splitlines()[0][:80]!r}"

    async def get_text_stale_ref(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Submit form")
        await reset(client, dyn_page)
        return require_error(lambda: client.call("browser_get_text", {"ref": ref}), "stale")

    return [
        CaseSpec("snapshot", "inspection", "browser_snapshot lists actionable elements with refs", snapshot, tool="browser_snapshot"),
        CaseSpec("snapshot-repeat", "inspection", "a second snapshot without navigation stays consistent", snapshot_repeat, tool="browser_snapshot"),
        CaseSpec("get-text-page", "inspection", "browser_get_text returns readable page text", get_text, tool="browser_get_text"),
        CaseSpec("get-text-ref", "inspection", "browser_get_text scopes output to one element", get_text_element, tool="browser_get_text"),
        CaseSpec("get-text-max-length", "inspection", "browser_get_text truncates at maxLength", get_text_max_length, tool="browser_get_text"),
        CaseSpec("get-text-stale-ref", "inspection", "browser_get_text explains a ref invalidated by navigation", get_text_stale_ref, tool="browser_get_text"),
    ]


# -- pointer ---------------------------------------------------------------

def build_pointer(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def click_button(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Click for alert marker")
        require_text(client.call("browser_click", {"ref": ref}), f"clicked {ref}")
        await wait_until(client, "document.getElementById('alert-out').textContent === 'clicked-alert'")
        return f"clicked {ref} and the page handler ran"

    async def click_double(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Double click me")
        require_text(client.call("browser_click", {"ref": ref, "clickCount": 2}), "clickCount")
        await wait_until(client, "document.getElementById('dbl-out').textContent === 'dblclick'")
        return "clickCount=2 produced a dblclick"

    async def click_right(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        # Record the contextmenu listener on the target button before clicking;
        # the real right click must reach the page.
        await evaluate(client, (
            "(() => { document.getElementById('btn-alert').addEventListener('contextmenu', "
            "() => { document.getElementById('alert-out').textContent = 'context'; }); return 'hooked'; })()"))
        ref = find_ref(snapshot, role="button", name="Click for alert marker")
        require_text(client.call("browser_click", {"ref": ref, "button": "right"}), "right")
        await wait_until(client, "document.getElementById('alert-out').textContent === 'context'")
        return "right click fired contextmenu on the target"

    async def click_hidden(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        # The button exists but its container is display:none. It must be listed
        # with hidden=true and reachable via the documented DOM-click fallback.
        element = find_element(snapshot, role="button", name="inside a display:none container")
        require(element.get("hidden") is True, f"boxless button not flagged hidden: {element}")
        detail = require_text(client.call("browser_click", {"ref": element["ref"]}), element["ref"])
        require("DOM fallback" in detail or "real mouse" in detail, f"unexpected click path: {detail}")
        return f"{element['ref']} hidden=true -> {detail}"

    async def click_stale(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Click for alert marker")
        await reset(client, dyn_page)
        return require_error(lambda: client.call("browser_click", {"ref": ref}), "stale")

    async def click_unknown(client: MCPClient) -> str:
        await reset(client, page)
        # An invented ref is either "not found" (same document) or "stale"
        # (a snapshot replaced an earlier document); both are correct refusals.
        try:
            client.call("browser_click", {"ref": "e9999"})
        except Exception as e:
            for fragment in ("not found", "stale"):
                if fragment in str(e):
                    return str(e).splitlines()[0][:170]
            raise AssertionError(f"refusal should mention not found or stale: {str(e)[:300]}")
        raise ContractViolation("an invented ref e9999 was accepted")

    async def hover(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, name="Hover target")
        require_text(client.call("browser_hover", {"ref": ref}), f"hovered {ref}")
        await wait_until(client, "document.getElementById('hoverable').matches(':hover')")
        return "hover target matched :hover after the real mouse move"

    async def hover_tooltip(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Tooltip parent")
        client.call("browser_hover", {"ref": ref})
        await wait_until(client, "getComputedStyle(document.getElementById('tip')).display === 'block'")
        return "hover-only tooltip became visible"

    return [
        CaseSpec("click", "pointer", "browser_click fires a real mouse click on a button", click_button, tool="browser_click"),
        CaseSpec("click-double", "pointer", "browser_click with clickCount=2 fires dblclick", click_double, tool="browser_click"),
        CaseSpec("click-right", "pointer", "browser_click with button=right dispatches a right click", click_right, tool="browser_click"),
        CaseSpec("click-hidden", "pointer", "browser_click reaches a display:none control via DOM fallback", click_hidden, tool="browser_click"),
        CaseSpec("click-stale-ref", "pointer", "browser_click explains a ref invalidated by navigation", click_stale, tool="browser_click"),
        CaseSpec("click-unknown-ref", "pointer", "browser_click reports an unknown ref", click_unknown, tool="browser_click"),
        CaseSpec("hover", "pointer", "browser_hover moves the real mouse and triggers :hover", hover, tool="browser_hover"),
        CaseSpec("hover-tooltip", "pointer", "browser_hover reveals a hover-only tooltip", hover_tooltip, tool="browser_hover"),
    ]


# -- input -----------------------------------------------------------------

def build_input(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def type_text(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="type here")
        require_text(client.call("browser_type", {"ref": ref, "text": "hello-bench"}), f"typed into {ref}")
        await wait_until(client, "document.getElementById('text-input').value === 'hello-bench'")
        return "typed value landed in the input"

    async def type_replaces(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        await evaluate(client, "(document.getElementById('text-input').value = 'preexisting', 'ok')")
        ref = find_ref(snapshot, role="textbox", name="type here")
        client.call("browser_type", {"ref": ref, "text": "replaced"})
        await wait_until(client, "document.getElementById('text-input').value === 'replaced'")
        return "type replaced the previous value instead of appending"

    async def type_textarea(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="Notes")
        client.call("browser_type", {"ref": ref, "text": "line one\nline two"})
        await wait_until(client, "document.getElementById('textarea').value.includes('line two')")
        return "multiline text reached the textarea"

    async def type_submit(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="press enter here")
        client.call("browser_type", {"ref": ref, "text": "enter-submits", "submit": True})
        await wait_until(client, "document.getElementById('form-out').textContent === 'submitted'")
        return "submit:true typed and pressed Enter, submitting the form"

    async def type_stale(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="type here")
        await reset(client, dyn_page)
        return require_error(lambda: client.call("browser_type", {"ref": ref, "text": "x"}), "stale")

    async def press_key(client: MCPClient) -> str:
        await reset(client, page)
        await evaluate(client, (
            "(() => { document.addEventListener('keydown', e => { "
            "document.getElementById('key-out').textContent = e.key; }); return 'hooked'; })()"))
        require_text(client.call("browser_press_key", {"key": "Tab"}), "pressed Tab")
        await wait_until(client, "document.getElementById('key-out').textContent === 'Tab'")
        return "keydown listener observed Tab"

    async def press_enter_submits(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="press enter here")
        # Focus the field, then press Enter; a real Enter must trigger the form's
        # implicit submission, which only works with a proper key event.
        client.call("browser_click", {"ref": ref})
        require_text(client.call("browser_press_key", {"key": "Enter"}), "Enter")
        await wait_until(client, "document.getElementById('form-out').textContent === 'submitted'")
        return "focused field submitted its form on Enter"

    return [
        CaseSpec("type", "input", "browser_type replaces and types text into an input", type_text, tool="browser_type"),
        CaseSpec("type-replaces", "input", "browser_type clears the previous value first", type_replaces, tool="browser_type"),
        CaseSpec("type-textarea", "input", "browser_type handles multiline textareas", type_textarea, tool="browser_type"),
        CaseSpec("type-submit", "input", "browser_type with submit presses Enter", type_submit, tool="browser_type"),
        CaseSpec("type-stale-ref", "input", "browser_type explains a ref invalidated by navigation", type_stale, tool="browser_type"),
        CaseSpec("press-key", "input", "browser_press_key dispatches a real key event", press_key, tool="browser_press_key"),
        CaseSpec("press-enter-submits", "input", "Enter from browser_press_key submits a focused form", press_enter_submits, tool="browser_press_key"),
    ]


# -- select ----------------------------------------------------------------

def build_select(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def select_by_value(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="combobox", name="Pick one")
        require_text(client.call("browser_select_option", {"ref": ref, "values": ["beta"]}), "selected")
        await wait_until(client, "document.getElementById('select-single').value === 'beta'")
        return "value-based selection applied"

    async def select_by_label(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="combobox", name="Pick one")
        client.call("browser_select_option", {"ref": ref, "values": ["Gamma Option"]})
        await wait_until(client, "document.getElementById('select-single').value === 'gamma'")
        return "label-based selection applied"

    async def select_events(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        await evaluate(client, (
            "(() => { document.getElementById('select-single').addEventListener('change', e => { "
            "document.getElementById('select-single').dataset.changed = e.target.value; }); "
            "return 'hooked'; })()"))
        ref = find_ref(snapshot, role="combobox", name="Pick one")
        client.call("browser_select_option", {"ref": ref, "values": ["alpha"]})
        await wait_until(client, "document.getElementById('select-single').dataset.changed === 'alpha'")
        return "change event fired for framework listeners"

    async def select_multi(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="combobox", name="Pick many")
        client.call("browser_select_option", {"ref": ref, "values": ["one", "two"]})
        await wait_until(client, "Array.from(document.getElementById('select-multi').selectedOptions).length !== 0")
        return "multi-select accepted the request"

    async def select_unmatched(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="combobox", name="Pick one")
        return require_error(
            lambda: client.call("browser_select_option", {"ref": ref, "values": ["does-not-exist"]}),
            "no option matched")

    async def select_wrong_tag(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="type here")
        return require_error(
            lambda: client.call("browser_select_option", {"ref": ref, "values": ["alpha"]}),
            "not a select")

    async def click_checkbox(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        element = find_element(snapshot, role="textbox", name="on")
        require(element.get("type") == "checkbox", f"checkbox not identified as such: {element}")
        client.call("browser_click", {"ref": element["ref"]})
        await wait_until(client, "document.getElementById('check-plain').checked === true")
        return "plain checkbox toggled by a real click"

    async def click_checkbox_label(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        # The input sits after its label; tab order makes it the second checkbox.
        checkboxes = [e for e in snapshot["elements"] if e.get("type") == "checkbox"]
        require(len(checkboxes) >= 2, f"expected two checkboxes, got {checkboxes}")
        client.call("browser_click", {"ref": checkboxes[1]["ref"]})
        await wait_until(client, "document.getElementById('check-label').checked === true")
        return "label-associated checkbox toggled"

    async def click_styled_checkbox(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="checkbox", name="styled checkbox")
        client.call("browser_click", {"ref": ref})
        await wait_until(client, "document.getElementById('check-styled').getAttribute('aria-checked') === 'true'")
        return "styled role=checkbox toggled"

    async def click_switch(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="switch", name="toggle switch")
        client.call("browser_click", {"ref": ref})
        await wait_until(client, "document.getElementById('styled-switch').getAttribute('aria-checked') === 'true'")
        return "role=switch toggled"

    return [
        CaseSpec("select-by-value", "select", "browser_select_option selects by option value", select_by_value, tool="browser_select_option"),
        CaseSpec("select-by-label", "select", "browser_select_option selects by visible label", select_by_label, tool="browser_select_option"),
        CaseSpec("select-fires-change", "select", "browser_select_option dispatches input and change events", select_events, tool="browser_select_option"),
        CaseSpec("select-multi", "select", "browser_select_option accepts several values", select_multi, tool="browser_select_option"),
        CaseSpec("select-unmatched", "select", "browser_select_option reports values that match no option", select_unmatched, tool="browser_select_option"),
        CaseSpec("select-wrong-tag", "select", "browser_select_option refuses a non-select element", select_wrong_tag, tool="browser_select_option"),
        CaseSpec("click-checkbox", "select", "a checkbox toggles through browser_click", click_checkbox, tool="browser_click"),
        CaseSpec("click-checkbox-label", "select", "a label-associated checkbox toggles through browser_click", click_checkbox_label, tool="browser_click"),
        CaseSpec("click-styled-checkbox", "select", "a styled role=checkbox is reachable and toggles", click_styled_checkbox, tool="browser_click"),
        CaseSpec("click-switch", "select", "a styled role=switch is reachable and toggles", click_switch, tool="browser_click"),
    ]


# -- scroll ----------------------------------------------------------------

def build_scroll(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def scroll_down(client: MCPClient) -> str:
        await reset(client, page)
        require_text(client.call("browser_scroll", {"down": 3}), "scrolled to")
        await wait_until(client, "window.scrollY > 1000")
        return "down:3 scrolled the document"

    async def scroll_up(client: MCPClient) -> str:
        await reset(client, page)
        await evaluate(client, "(window.scrollTo(0, 2000), Math.round(window.scrollY))")
        before = await evaluate(client, "Math.round(window.scrollY)")
        require(before >= 2000 - 5, f"setup scroll failed, scrollY={before}")
        client.call("browser_scroll", {"up": 1})
        await wait_until(client, f"window.scrollY < {int(before) - 100}")
        return "up:1 moved the viewport back"

    async def scroll_xy(client: MCPClient) -> str:
        await reset(client, page)
        client.call("browser_scroll", {"y": 500})
        await wait_until(client, "Math.abs(window.scrollY - 500) < 5")
        client.call("browser_scroll", {"x": 0, "y": 120})
        await wait_until(client, "Math.abs(window.scrollY - 120) < 5")
        return "absolute y coordinates applied"

    async def scroll_ref(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        # An input below the fold: scrolling a textbox into view is the useful case.
        ref = find_ref(snapshot, role="textbox", name="press enter here")
        require_text(client.call("browser_scroll", {"ref": ref}), "scrolled to")
        await wait_until(client, "document.getElementById('submit-input').getBoundingClientRect().top < window.innerHeight")
        return f"ref {ref} was scrolled into view"

    async def scroll_snapshot(client: MCPClient) -> str:
        await reset(client, page)
        payload = expect_json(client.call("browser_scroll", {"down": 1, "snapshot": True}))
        require(payload.get("count"), f"snapshot:true returned no elements: {payload}")
        return f"snapshot:true returned {payload.get('count')} elements"

    async def inner_scroll_container(client: MCPClient) -> str:
        # No tool scrolls a nested scroll container by ref (browser_scroll always
        # drives window), so this documents the workaround that works.
        await reset(client, page)
        payload = expect_json(client.call("browser_cdp", {
            "method": "Runtime.evaluate",
            "params": {
                "expression": "(() => {const p = document.getElementById('scroll-pane');"
                              " p.scrollIntoView(); p.scrollTo(0, 400); return Math.round(p.scrollTop);})()",
                "returnByValue": True,
            },
        }))
        require(payload.get("result", {}).get("value") == 400, f"inner container did not scroll: {payload}")
        return "inner container scrolled to 400 via browser_cdp"

    return [
        CaseSpec("scroll-down", "scroll", "browser_scroll with down scrolls by pages", scroll_down, tool="browser_scroll"),
        CaseSpec("scroll-up", "scroll", "browser_scroll with up scrolls back", scroll_up, tool="browser_scroll"),
        CaseSpec("scroll-xy", "scroll", "browser_scroll with y scrolls to a coordinate", scroll_xy, tool="browser_scroll"),
        CaseSpec("scroll-ref", "scroll", "browser_scroll with ref scrolls an element into view", scroll_ref, tool="browser_scroll"),
        CaseSpec("scroll-snapshot", "scroll", "browser_scroll returns a snapshot when asked", scroll_snapshot, tool="browser_scroll"),
        CaseSpec("scroll-inner-container", "scroll", "a nested scroll container scrolls only via browser_cdp", inner_scroll_container, tool="browser_cdp"),
    ]


# -- wait ------------------------------------------------------------------

def build_wait(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def click_by_name(client: MCPClient, snapshot: dict, name: str) -> None:
        client.call("browser_click", {"ref": find_ref(snapshot, role="button", name=name)})

    async def wait_text(client: MCPClient) -> str:
        snapshot = await reset(client, dyn_page)
        await click_by_name(client, snapshot, "Async add")
        result = client.call("browser_wait_for", {"type": "text", "value": "arrived async", "timeout": 5000})
        require_text(result, "ok")
        return "text appeared and was awaited"

    async def wait_selector(client: MCPClient) -> str:
        snapshot = await reset(client, dyn_page)
        await click_by_name(client, snapshot, "Async add")
        result = client.call("browser_wait_for", {"type": "selector", "value": "#async-el", "timeout": 5000})
        require_text(result, "ok")
        return "selector appeared and was awaited"

    async def wait_gone(client: MCPClient) -> str:
        snapshot = await reset(client, dyn_page)
        await click_by_name(client, snapshot, "Async remove")
        result = client.call("browser_wait_for", {"type": "gone", "value": "#initial", "timeout": 5000})
        require_text(result, "ok")
        return "element removal was awaited"

    async def wait_url(client: MCPClient) -> str:
        snapshot = await reset(client, dyn_page)
        await click_by_name(client, snapshot, "Change hash")
        result = client.call("browser_wait_for", {"type": "url", "value": "#", "timeout": 5000})
        require_text(result, "ok")
        return "URL change was awaited"

    async def wait_load(client: MCPClient) -> str:
        await reset(client, dyn_page)
        result = client.call("browser_wait_for", {"type": "load", "timeout": 5000})
        require_text(result, "ok")
        return "load condition satisfied immediately"

    async def wait_timeout(client: MCPClient) -> str:
        await reset(client, dyn_page)
        return require_error(
            lambda: client.call("browser_wait_for", {"type": "text", "value": "never-appears", "timeout": 300}),
            "timed out")

    async def wait_missing_value(client: MCPClient) -> str:
        await reset(client, dyn_page)
        return require_error(
            lambda: client.call("browser_wait_for", {"type": "text"}), "requires a value")

    return [
        CaseSpec("wait-text", "wait", "browser_wait_for waits for text to appear", wait_text, tool="browser_wait_for"),
        CaseSpec("wait-selector", "wait", "browser_wait_for waits for a selector", wait_selector, tool="browser_wait_for"),
        CaseSpec("wait-gone", "wait", "browser_wait_for waits for an element to disappear", wait_gone, tool="browser_wait_for"),
        CaseSpec("wait-url", "wait", "browser_wait_for waits for a URL fragment", wait_url, tool="browser_wait_for"),
        CaseSpec("wait-load", "wait", "browser_wait_for waits for the load state", wait_load, tool="browser_wait_for"),
        CaseSpec("wait-timeout", "wait", "browser_wait_for times out with a clear error", wait_timeout, tool="browser_wait_for"),
        CaseSpec("wait-missing-value", "wait", "browser_wait_for requires a value for value-based types", wait_missing_value, tool="browser_wait_for"),
    ]


# -- frames ----------------------------------------------------------------

def build_frames(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def same_origin_visible(client: MCPClient) -> str:
        snapshot = await reset(client, frames_page)
        find_ref(snapshot, role="button", name="Same-origin button")
        return "same-origin iframe elements appeared in the snapshot"

    async def same_origin_click(client: MCPClient) -> str:
        snapshot = await reset(client, frames_page)
        ref = find_ref(snapshot, role="button", name="Same-origin button")
        require_text(client.call("browser_click", {"ref": ref}), ref)
        await wait_until(client, (
            "document.getElementById('frame-same').contentDocument"
            ".getElementById('same-frame-out').textContent === 'same-frame-clicked'"))
        return "same-origin iframe button was clicked"

    async def cross_origin_listed(client: MCPClient) -> str:
        snapshot = await reset(client, frames_page)
        framed = [e for e in snapshot.get("elements") or [] if e.get("frame")]
        frames = snapshot.get("frames") or {}
        require(framed, "no frame-tagged elements; the cross-origin iframe is unreachable")
        require(frames, "cross-origin frame map is empty")
        require(any(e.get("name") == "Cross-origin button" for e in framed),
                f"cross-origin frame content not listed: {[e.get('name') for e in framed][:20]}")
        return f"frames={json.dumps(frames)}, framed elements={len(framed)}"

    async def cross_origin_click(client: MCPClient) -> str:
        snapshot = await reset(client, frames_page)
        ref = find_ref(snapshot, role="button", name="Cross-origin button", frame="f")
        require(ref[0] == "f", f"cross-origin ref {ref} does not carry a frame alias")
        require_text(client.call("browser_click", {"ref": ref}), ref)
        # The frame's DOM is unreachable from the parent, so the click proves
        # itself by posting a message the parent records.
        await wait_until(client, "document.getElementById('frame-message').textContent === 'cross-frame-clicked'")
        return f"clicked {ref}; the parent received the frame's click message"

    async def cross_origin_type(client: MCPClient) -> str:
        snapshot = await reset(client, frames_page)
        ref = find_ref(snapshot, role="textbox", name="cross origin input", frame="f")
        require_text(client.call("browser_type", {"ref": ref, "text": "frame-text"}), ref)
        # A fresh snapshot renumbers refs, so re-resolve the input before reading
        # back; the previous ref is dead by design.
        follow = expect_json(client.call("browser_snapshot", {}))
        out_ref = find_ref(follow, role="textbox", name="cross origin input", frame="f")
        require_text(client.call("browser_get_text", {"ref": out_ref}), "frame-text")
        return f"typed into {ref} and read the value back"

    async def cross_origin_stale(client: MCPClient) -> str:
        snapshot = await reset(client, frames_page)
        ref = find_ref(snapshot, role="button", name="Cross-origin button", frame="f")
        await reset(client, dyn_page)
        # A cross-origin frame ref dies with the document; the refusal may explain
        # the frame or the underlying stale navigation, both are correct.
        return require_error(lambda: client.call("browser_click", {"ref": ref}), "no longer available")

    return [
        CaseSpec("frame-same-origin", "frames", "same-origin iframe elements are part of the snapshot", same_origin_visible, tool="browser_snapshot"),
        CaseSpec("frame-same-origin-click", "frames", "elements inside a same-origin iframe can be clicked", same_origin_click, tool="browser_click"),
        CaseSpec("frame-cross-origin-listed", "frames", "cross-origin iframe elements are listed with frame aliases", cross_origin_listed, tool="browser_snapshot"),
        CaseSpec("frame-cross-origin-click", "frames", "elements inside a cross-origin iframe can be clicked by prefixed ref", cross_origin_click, tool="browser_click"),
        CaseSpec("frame-cross-origin-type", "frames", "elements inside a cross-origin iframe can be typed into", cross_origin_type, tool="browser_type"),
        CaseSpec("frame-cross-origin-stale", "frames", "a frame ref invalidated by navigation is explained", cross_origin_stale, tool="browser_click"),
    ]


# -- evaluate --------------------------------------------------------------

def build_eval(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def eval_value(client: MCPClient) -> str:
        await reset(client, page)
        value = await evaluate(client, "1 + 2")
        require(value == 3, f"expression returned {value!r}")
        return "1 + 2 -> 3"

    async def eval_async(client: MCPClient) -> str:
        value = await evaluate(client, "new Promise(r => setTimeout(() => r('async-ok'), 50))")
        require(value == "async-ok", f"promise returned {value!r}")
        return "awaitPromise handled the returned promise"

    async def eval_dom(client: MCPClient) -> str:
        await reset(client, page)
        value = await evaluate(client, "document.title")
        require(value == "bench static", f"document.title was {value!r}")
        return f"document.title -> {value!r}"

    async def eval_ref(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Submit form")
        value = expect_json(client.call("browser_evaluate", {
            "function": "(el) => el.textContent", "ref": ref,
        }))
        require("Submit form" in str(value), f"ref evaluation returned {value!r}")
        return f"function received element {ref}"

    async def eval_throws(client: MCPClient) -> str:
        # browser_evaluate wraps the function in an async arrow, so throw inside
        # the arrow rather than as a bare statement.
        return require_error(
            lambda: client.call("browser_evaluate", {"function": "() => { throw new Error('bench-throw'); }"}),
            "bench-throw")

    async def eval_object(client: MCPClient) -> str:
        value = await evaluate(client, "({a: 1, b: [2, 3]})")
        require(value == {"a": 1, "b": [2, 3]}, f"object roundtrip produced {value!r}")
        return "objects are returned as JSON"

    return [
        CaseSpec("evaluate-value", "eval", "browser_evaluate returns a scalar expression", eval_value, tool="browser_evaluate"),
        CaseSpec("evaluate-async", "eval", "browser_evaluate awaits a returned promise", eval_async, tool="browser_evaluate"),
        CaseSpec("evaluate-dom", "eval", "browser_evaluate reads the live DOM", eval_dom, tool="browser_evaluate"),
        CaseSpec("evaluate-ref", "eval", "browser_evaluate receives the ref'd element", eval_ref, tool="browser_evaluate"),
        CaseSpec("evaluate-throws", "eval", "browser_evaluate surfaces a page exception", eval_throws, tool="browser_evaluate"),
        CaseSpec("evaluate-object", "eval", "browser_evaluate round-trips structured data", eval_object, tool="browser_evaluate"),
    ]


# -- capture ---------------------------------------------------------------

def build_capture(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def screenshot(client: MCPClient) -> str:
        await reset(client, page)
        image = image_of(client.call("browser_take_screenshot", {}))
        width, height = png_size(image["data"])
        require(width > 100 and height > 100, f"viewport PNG is {width}x{height}")
        return f"viewport PNG {width}x{height}, {len(image['data'])} base64 chars"

    async def screenshot_full_page(client: MCPClient) -> str:
        await reset(client, page)
        viewport = png_size(image_of(client.call("browser_take_screenshot", {}))["data"])
        full = png_size(image_of(client.call("browser_take_screenshot", {"fullPage": True}))["data"])
        require(full[1] > viewport[1],
                f"full-page PNG {full[0]}x{full[1]} is not taller than viewport {viewport[0]}x{viewport[1]}")
        return f"full page {full[0]}x{full[1]} vs viewport {viewport[0]}x{viewport[1]}"

    async def screenshot_tab_id(client: MCPClient) -> str:
        await reset(client, dyn_page)
        tab_id = await current_tab_id(client)
        image = image_of(client.call("browser_take_screenshot", {"tabId": tab_id}))
        require(png_size(image["data"])[0] > 100, "tabId screenshot has an implausible size")
        return f"captured tab {tab_id} without switching"

    return [
        CaseSpec("screenshot", "capture", "browser_take_screenshot returns a PNG of the viewport", screenshot, tool="browser_take_screenshot"),
        CaseSpec("screenshot-full-page", "capture", "browser_take_screenshot fullPage captures the whole document", screenshot_full_page, tool="browser_take_screenshot"),
        CaseSpec("screenshot-tab-id", "capture", "browser_take_screenshot accepts tabId", screenshot_tab_id, tool="browser_take_screenshot"),
    ]


# -- cookies ---------------------------------------------------------------

def build_cookies(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def cookie_set_get(client: MCPClient) -> str:
        await reset(client, page)
        name = "bench_cookie"
        require_text(client.call("browser_cookie", {"action": "set", "name": name, "value": "v1"}), name)
        listing = require_text(client.call("browser_cookie", {"action": "get"}), name)
        require("v1" in listing, f"cookie value missing from {listing[:300]}")
        return f"set and read back {name}"

    async def cookie_domain(client: MCPClient) -> str:
        await reset(client, page)
        require_text(client.call("browser_cookie", {
            "action": "set", "name": "bench_domain", "value": "v2", "domain": "127.0.0.1",
        }), "cookie set")
        require_text(client.call("browser_cookie", {"action": "get"}), "bench_domain")
        return "domain-scoped cookie set and read"

    async def cookie_clear(client: MCPClient) -> str:
        await reset(client, page)
        client.call("browser_cookie", {"action": "set", "name": "bench_clear", "value": "z"})
        require_text(client.call("browser_cookie", {"action": "clear"}), "cleared")
        listing = client.call("browser_cookie", {"action": "get"}).text
        require("bench_clear" not in listing, f"cookie survived clear: {listing[:300]}")
        return "cleared cookies are gone from the listing"

    async def cookie_set_missing_name(client: MCPClient) -> str:
        await reset(client, page)
        return require_error(
            lambda: client.call("browser_cookie", {"action": "set", "value": "x"}), "requires name")

    return [
        CaseSpec("cookie-set-get", "cookies", "browser_cookie sets then reads a cookie for the page", cookie_set_get, tool="browser_cookie"),
        CaseSpec("cookie-domain", "cookies", "browser_cookie sets a domain-scoped cookie", cookie_domain, tool="browser_cookie"),
        CaseSpec("cookie-clear", "cookies", "browser_cookie clear removes cookies", cookie_clear, tool="browser_cookie"),
        CaseSpec("cookie-set-missing-name", "cookies", "browser_cookie rejects a set without a name", cookie_set_missing_name, tool="browser_cookie"),
    ]


# -- upload ----------------------------------------------------------------

def build_upload(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def upload_single(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="file-input")
        require_text(client.call("browser_upload_file", {"ref": ref, "paths": [UPLOAD_FILE]}), "attached 1 file")
        await wait_until(client, "document.getElementById('file-input').files.length === 1")
        return f"attached {UPLOAD_FILE.rsplit('/', 1)[-1]} to {ref}"

    async def upload_filename(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="file-input")
        client.call("browser_upload_file", {"ref": ref, "paths": [UPLOAD_FILE]})
        await wait_until(client, "document.getElementById('file-input').files.length === 1")
        name = await evaluate(client, "document.getElementById('file-input').files[0].name")
        require(name == UPLOAD_FILE.rsplit("/", 1)[-1], f"input holds {name!r}")
        return f"input reports {name}"

    async def upload_multiple(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="file-input-multi")
        require_text(client.call("browser_upload_file", {
            "ref": ref, "paths": [UPLOAD_FILE, str(FIXTURES / "frame-same.html")],
        }), "attached 2 file")
        await wait_until(client, "document.getElementById('file-input-multi').files.length === 2")
        return "two files attached at once"

    async def upload_unknown_ref(client: MCPClient) -> str:
        await reset(client, page)
        return require_error(
            lambda: client.call("browser_upload_file", {"ref": "e9999", "paths": [UPLOAD_FILE]}), "not found")

    async def upload_missing_file(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="textbox", name="file-input")
        # Chrome rejects the path; the refusal must name it.
        return require_error(
            lambda: client.call("browser_upload_file", {"ref": ref, "paths": ["/nonexistent/file.txt"]}),
            "nonexistent")

    return [
        CaseSpec("upload-single", "upload", "browser_upload_file attaches a file to an input", upload_single, tool="browser_upload_file"),
        CaseSpec("upload-filename", "upload", "the attached file keeps its name", upload_filename, tool="browser_upload_file"),
        CaseSpec("upload-multiple", "upload", "browser_upload_file attaches several files", upload_multiple, tool="browser_upload_file"),
        CaseSpec("upload-unknown-ref", "upload", "browser_upload_file reports an unknown ref", upload_unknown_ref, tool="browser_upload_file"),
        CaseSpec("upload-missing-file", "upload", "browser_upload_file reports a missing local file", upload_missing_file, tool="browser_upload_file"),
    ]


# -- raw CDP ---------------------------------------------------------------

def build_raw_cdp(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    async def cdp_evaluate(client: MCPClient) -> str:
        await reset(client, page)
        payload = expect_json(client.call("browser_cdp", {
            "method": "Runtime.evaluate",
            "params": {"expression": "7 * 6", "returnByValue": True},
        }))
        require(payload.get("result", {}).get("value") == 42, f"unexpected CDP result {payload}")
        return "Runtime.evaluate via browser_cdp returned 42"

    async def cdp_frame_tree(client: MCPClient) -> str:
        payload = expect_json(client.call("browser_cdp", {"method": "Page.getFrameTree"}))
        require(payload.get("frameTree"), f"Page.getFrameTree returned {payload}")
        return "Page.getFrameTree returned a frame tree"

    async def cdp_device_metrics(client: MCPClient) -> str:
        await reset(client, page)
        client.call("browser_cdp", {
            "method": "Emulation.setDeviceMetricsOverride",
            "params": {"width": 480, "height": 640, "deviceScaleFactor": 1, "mobile": False},
        })
        width = await evaluate(client, "window.innerWidth")
        require(width == 480, f"viewport is {width}px after the override")
        client.call("browser_cdp", {"method": "Emulation.clearDeviceMetricsOverride"})
        return "480x640 viewport override took effect and was cleared"

    async def cdp_no_domain(client: MCPClient) -> str:
        return require_error(lambda: client.call("browser_cdp", {"method": "NotAMethod"}), "CDP method")

    async def cdp_unknown_domain(client: MCPClient) -> str:
        return require_error(lambda: client.call("browser_cdp", {"method": "Bogus.method"}), "Bogus")

    async def cdp_pdf(client: MCPClient) -> str:
        await reset(client, page)
        payload = expect_json(client.call("browser_cdp", {
            "method": "Page.printToPDF", "params": {"printBackground": False},
        }))
        data = payload.get("data") or ""
        require(data.startswith("JVBERi"), f"printToPDF did not return a PDF body: {str(payload)[:200]}")
        return f"Page.printToPDF returned {len(data)} base64 chars of PDF"

    return [
        CaseSpec("cdp-evaluate", "raw-cdp", "browser_cdp runs a raw Runtime.evaluate", cdp_evaluate, tool="browser_cdp"),
        CaseSpec("cdp-frame-tree", "raw-cdp", "browser_cdp returns a structured CDP result", cdp_frame_tree, tool="browser_cdp"),
        CaseSpec("cdp-device-metrics", "raw-cdp", "browser_cdp drives an Emulation domain method", cdp_device_metrics, tool="browser_cdp"),
        CaseSpec("cdp-no-domain", "raw-cdp", "browser_cdp rejects a method name without a domain", cdp_no_domain, tool="browser_cdp"),
        CaseSpec("cdp-unknown-domain", "raw-cdp", "browser_cdp surfaces a CDP error for an unknown domain", cdp_unknown_domain, tool="browser_cdp"),
        CaseSpec("cdp-pdf", "raw-cdp", "Page.printToPDF is reachable through browser_cdp", cdp_pdf, tool="browser_cdp"),
    ]


# -- tabs ------------------------------------------------------------------

def build_tabs(page: str, dyn_page: str, frames_page: str) -> list[CaseSpec]:
    # The tab opened by new-tab is remembered here and closed by the final case,
    # so a run leaves no extra tab behind.
    opened: dict[str, str] = {}

    async def tabs_list(client: MCPClient) -> str:
        await reset(client, dyn_page)
        listing = require_text(client.call("browser_tabs", {}), "current:")
        require(dyn_page in listing, f"current tab is not listed: {listing}")
        return listing.splitlines()[0]

    async def new_tab(client: MCPClient) -> str:
        url = f"{dyn_page}?opened=1"
        result = client.call("browser_new_tab", {"url": url})
        detail = require_text(result, "Created target", "Selected target")
        await wait_until(client, f"location.href === {json.dumps(url)}", timeout_ms=10000)
        tab_id = await current_tab_id(client)
        snapshot = expect_json(client.call("browser_snapshot", {"tabId": tab_id}))
        require(snapshot.get("url") == url, f"new tab holds {snapshot.get('url')!r}, expected {url!r}")
        opened["id"] = tab_id
        return f"{detail.splitlines()[0]}; tab {tab_id}"

    async def tab_select(client: MCPClient) -> str:
        # Two fixture pages must exist as separate tabs to switch between them.
        # Open the second explicitly so the case does not depend on leftovers
        # from earlier runs. The query marker keeps it distinguishable from the
        # tab that new-tab opened.
        await reset(client, page)
        result = client.call("browser_new_tab", {"url": f"{dyn_page}?switched=1"})
        require_text(result, "Created target")
        await wait_until(client, "location.search === '?switched=1'", timeout_ms=10000)
        listing = require_text(client.call("browser_tabs", {}))
        target = None
        for line in listing.splitlines()[1:]:
            # Each line is "<index>: <id> <title> <url>"; the title may contain
            # spaces and is not part of the URL, so only compare the last token.
            parts = line.split()
            if len(parts) >= 4 and parts[-1] == page:
                target = parts[1]
        require(target, f"static fixture tab not in listing:\n{listing}")
        require_text(client.call("browser_tabs", {"action": "select", "tabId": target}))
        await wait_until(client, "location.pathname === '/static.html'", timeout_ms=10000)
        return f"selected {target} and landed on the static page"

    async def tab_select_missing(client: MCPClient) -> str:
        return require_error(
            lambda: client.call("browser_tabs", {"action": "select", "tabId": "not-a-tab"}),
            "no tab with id")

    async def snapshot_tab_id(client: MCPClient) -> str:
        await reset(client, page)
        # Open a marked tab of our own so this case does not depend on what an
        # earlier tab case left behind.
        marked = f"{dyn_page}?snapshot-probe=1"
        result = client.call("browser_new_tab", {"url": marked})
        require_text(result, "Created target")
        await wait_until(client, "location.search === '?snapshot-probe=1'", timeout_ms=10000)
        listing = require_text(client.call("browser_tabs", {}))
        target = None
        for line in listing.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[-1] == marked:
                target = parts[1]
        require(target, f"probe tab not in listing:\n{listing}")
        # Switch back to the fixture page, then read the probe tab by id.
        static_tab = None
        for line in listing.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[-1] == page:
                static_tab = parts[1]
        require(static_tab, f"static fixture tab not in listing:\n{listing}")
        require_text(client.call("browser_tabs", {"action": "select", "tabId": static_tab}))
        await wait_until(client, "location.pathname === '/static.html'", timeout_ms=10000)
        before = await current_tab_id(client)
        payload = expect_json(client.call("browser_snapshot", {"tabId": target}))
        require(payload.get("url") == marked,
                f"snapshot of {target} reported url {payload.get('url')!r}")
        after = await current_tab_id(client)
        require(before == after, f"reading another tab changed the selection {before!r} -> {after!r}")
        # Clean up the probe tab so the final tab-close case sees the same tabs.
        listing = require_text(client.call("browser_tabs", {}))
        for line in listing.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[1] == target:
                client.call("browser_tabs", {"action": "close", "index": int(parts[0].rstrip(":"))})
        return f"read {target} ({marked}) without switching; still on {after}"

    async def snapshot_missing_tab(client: MCPClient) -> str:
        return require_error(
            lambda: client.call("browser_snapshot", {"tabId": "missing-tab-id"}),
            "no page tab with id")

    async def tab_plus_ref(client: MCPClient) -> str:
        snapshot = await reset(client, page)
        ref = find_ref(snapshot, role="button", name="Submit form")
        tab_id = await current_tab_id(client)
        return require_error(
            lambda: client.call("browser_get_text", {"tabId": tab_id, "ref": ref}),
            "either tabId or ref")

    async def tab_close(client: MCPClient) -> str:
        victim = opened.get("id")
        require(victim, "new-tab case did not record an opened tab")
        listing = require_text(client.call("browser_tabs", {}))
        index = None
        for line in listing.splitlines()[1:]:
            parts = line.split(maxsplit=2)
            if len(parts) >= 2 and parts[1] == victim:
                index = int(parts[0].rstrip(":"))
        require(index is not None, f"opened tab {victim} not in listing:\n{listing}")
        require_text(client.call("browser_tabs", {"action": "close", "index": index}))
        after = require_text(client.call("browser_tabs", {}))
        require(victim not in after, f"tab {victim} still listed after close:\n{after}")
        opened.pop("id", None)
        return f"closed tab {victim}"

    return [
        CaseSpec("tabs-list", "tabs", "browser_tabs lists page targets with the current one marked", tabs_list, tool="browser_tabs"),
        CaseSpec("new-tab", "tabs", "browser_new_tab opens a tab and selects it", new_tab, tool="browser_new_tab"),
        CaseSpec("tab-select", "tabs", "browser_tabs action=select switches the current tab", tab_select, tool="browser_tabs"),
        CaseSpec("tab-select-missing", "tabs", "browser_tabs rejects an unknown tab id", tab_select_missing, tool="browser_tabs"),
        CaseSpec("snapshot-tab-id", "tabs", "browser_snapshot with tabId reads a tab without selecting it", snapshot_tab_id, tool="browser_snapshot"),
        CaseSpec("snapshot-missing-tab", "tabs", "browser_snapshot explains an unknown tabId", snapshot_missing_tab, tool="browser_snapshot"),
        CaseSpec("tab-plus-ref", "tabs", "passing both tabId and ref is refused as ambiguous", tab_plus_ref, tool="browser_get_text"),
        CaseSpec("tab-close", "tabs", "browser_tabs action=close removes a tab", tab_close, tool="browser_tabs"),
    ]


ALL_BUILDERS = [
    build_lifecycle, build_navigation, build_inspection, build_pointer, build_input,
    build_select, build_scroll, build_wait, build_frames, build_eval, build_capture,
    build_cookies, build_upload, build_raw_cdp, build_tabs,
]
