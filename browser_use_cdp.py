#!/usr/bin/env python3
"""MCP Streamable HTTP server for an already-running Chrome CDP browser.

This program never starts Chrome. Configure the existing browser with CDP_HOST/CDP_PORT.
"""
from __future__ import annotations
import asyncio, json, logging, os, platform, socket, sys, traceback, urllib.error, urllib.request, uuid
from typing import Any
from urllib.parse import urlsplit
from aiohttp import ClientSession, WSMsgType, web

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("browser-use-cdp")

CDP_HOST = os.getenv("CDP_HOST", "127.0.0.1")
CDP_PORT = int(os.getenv("CDP_PORT", "9222"))
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8765"))
PROTOCOL = "2024-11-05"

class CDP:
    def __init__(self, ws_url: str):
        self.ws_url, self.session, self.ws, self.seq = ws_url, None, None, 0
        # One WebSocket carries every command. aiohttp forbids two concurrent
        # receive() calls, so all request/response round-trips are serialized.
        self._lock = asyncio.Lock()

    async def connect(self):
        log.info("CDP connecting: %s", self.ws_url)
        self.session = ClientSession()
        self.ws = await self.session.ws_connect(self.ws_url, max_msg_size=32 * 1024 * 1024)
        log.info("CDP connected: %s", self.ws_url)

    async def close(self):
        if self.ws is not None:
            await self.ws.close()
        if self.session is not None:
            await self.session.close()
        self.ws = self.session = None

    async def call(self, method: str, params: dict | None = None):
        async with self._lock:
            self.seq += 1
            ident = self.seq
            await self.ws.send_str(json.dumps({"id": ident, "method": method, "params": params or {}}))
            while True:
                message = await self.ws.receive()
                if message.type == WSMsgType.TEXT:
                    msg = json.loads(message.data)
                elif message.type == WSMsgType.BINARY:
                    msg = json.loads(message.data)
                elif message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                    raise RuntimeError(f"CDP WebSocket closed while waiting for {method}: {message.type}")
                else:
                    continue
                # Ignore async events (no id) and late replies to other commands.
                if msg.get("id") != ident:
                    continue
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", str(msg["error"])))
                return msg.get("result", {})

    async def js(self, expression: str):
        result = await self.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        })
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"].get("text", "JavaScript evaluation failed"))
        return result.get("result", {}).get("value")

async def json_url(path: str, method: str = "GET"):
    url = f"http://{CDP_HOST}:{CDP_PORT}{path}"
    log.info("CDP HTTP %s start url=%s host=%s port=%s path=%s", method, url, CDP_HOST, CDP_PORT, path)
    def read():
        try:
            req = urllib.request.Request(url, method=method)
            with urllib.request.urlopen(req, timeout=3) as response:
                data = json.load(response)
                log.info("CDP HTTP %s success url=%s status=%s content_type=%s", method, url, response.status, response.headers.get("Content-Type"))
                return data
        except urllib.error.HTTPError as e:
            log.error("CDP HTTP rejected url=%s status=%s reason=%s body=%s", url, e.code, e.reason, e.read(1000))
            raise RuntimeError(f"CDP HTTP endpoint rejected {url}: HTTP {e.code} {e.reason}") from e
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            log.error("CDP HTTP connection refused/unreachable url=%s reason_type=%s reason=%r", url, type(reason).__name__, reason, exc_info=True)
            raise RuntimeError(f"Cannot connect to CDP HTTP endpoint {url}: {reason}") from e
        except TimeoutError as e:
            log.error("CDP HTTP timeout url=%s timeout_seconds=3", url, exc_info=True)
            raise RuntimeError(f"Timed out connecting to CDP HTTP endpoint {url}") from e
        except Exception as e:
            log.error("CDP HTTP unexpected failure url=%s error_type=%s error=%s", url, type(e).__name__, e, exc_info=True)
            raise
    return await asyncio.to_thread(read)

async def cdp_version() -> str:
    return (await json_url("/json/version"))["webSocketDebuggerUrl"]

def rebase_ws_url(ws_url: str) -> str:
    """Rewrite the host/port of a CDP ws URL onto the configured CDP_HOST/CDP_PORT.

    /json/version reports the URL the *browser itself* sees (often
    ws://localhost:9222/... or ws://127.0.0.1:9222/...). When Chrome is reached
    through a remote host, container, SSH tunnel or port-forward, that reported
    host is unreachable or may point at a *different* local Chrome, and connecting
    to the wrong browser is what produces "no browser is open".
    """
    parsed = urlsplit(ws_url)
    host = CDP_HOST
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    rebuilt = parsed._replace(netloc=f"{host}:{CDP_PORT}").geturl()
    if rebuilt != ws_url:
        log.info("Rebased browser ws url %s -> %s (CDP_HOST/CDP_PORT override)", ws_url, rebuilt)
    return rebuilt

async def cdp_tabs():
    return await json_url("/json/list")

def ref_expr(ref: str) -> str:
    return f"document.querySelector('[data-abu-ref={json.dumps(ref)}]')"

# Snapshot script.
#
# The previous version dropped any element whose accessible name resolved to an
# empty string, which made common search boxes (no aria-label, no placeholder,
# empty value) impossible to target. It now falls back through several naming
# sources, keeps unnamed-but-interactive elements, reports visibility, checked /
# disabled state, and lists <select> options so a single snapshot is enough to
# pick a value.
SNAPSHOT_JS = r'''(() => {
  let n=0, out=[]; const seen=new WeakSet();
  const INTERACTIVE = {A:1,BUTTON:1,INPUT:1,TEXTAREA:1,SELECT:1,OPTION:1,LABEL:1,SUMMARY:1};
  const ROLES = {A:'link',BUTTON:'button',INPUT:'textbox',TEXTAREA:'textbox',SELECT:'combobox'};
  function txt(v){ return typeof v === 'string' ? v.trim().replace(/\s+/g,' ') : ''; }
  function visible(e){
    if (!e.getClientRects || !e.getClientRects().length) return false;
    const s = getComputedStyle(e);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  }
  function label(e){
    const byFor = e.id ? document.querySelector('label[for="' + CSS.escape(e.id) + '"]') : null;
    if (byFor) return txt(byFor.innerText);
    const wrap = e.closest && e.closest('label');
    if (wrap) return txt(wrap.innerText);
    return '';
  }
  function nameOf(e){
    return txt(e.getAttribute && e.getAttribute('aria-label'))
      || txt(e.getAttribute && e.getAttribute('placeholder'))
      || txt(e.getAttribute && e.getAttribute('title'))
      || txt(e.getAttribute && e.getAttribute('name'))
      || label(e)
      || txt(e.innerText)
      || txt(e.value)
      || txt(e.getAttribute && e.getAttribute('alt'))
      || txt(e.id)
      || txt(e.getAttribute && e.getAttribute('type'))
      || '';
  }
  function walk(e, depth=0){
    if (!e || seen.has(e) || depth > 14) return; seen.add(e);
    const role = (e.getAttribute && e.getAttribute('role')) || ROLES[e.tagName] || '';
    const interactive = INTERACTIVE[e.tagName] || (e.hasAttribute && e.hasAttribute('onclick'))
      || (e.getAttribute && e.getAttribute('tabindex') !== null);
    const vis = visible(e);
    if((role || interactive) && vis){
      const name = nameOf(e).slice(0,160);
      const ref = 'e' + (++n);
      e.setAttribute('data-abu-ref', ref);
      const item = {ref, role: role || e.tagName.toLowerCase(), name};
      const tag = e.tagName;
      if (tag === 'INPUT') { item.type = e.type; if (e.type === 'checkbox' || e.type === 'radio') item.checked = e.checked; }
      if (tag === 'BUTTON' || tag === 'INPUT') { if (e.disabled) item.disabled = true; }
      if (e.value && tag !== 'SELECT' && (tag === 'INPUT' || tag === 'TEXTAREA')) item.value = txt(e.value).slice(0,80);
      if (tag === 'SELECT') {
        item.options = Array.from(e.options).slice(0,40).map(o => ({value:o.value, text:txt(o.text).slice(0,60), selected:o.selected}));
      }
      if (e.getAttribute && e.getAttribute('href')) {
        const h = e.getAttribute('href'); if (h && h !== '#' && h.length < 200) item.href = h;
      }
      out.push(item);
    }
    for(const c of e.children || []) walk(c, depth+1);
  }
  walk(document.body);
  return out;
})()'''

TOOLS = [
 {"name":"browser_navigate","description":"Navigate the current tab.","inputSchema":{"type":"object","properties":{"url":{"type":"string"}},"required":["url"]}},
 {"name":"browser_snapshot","description":"Return the actionable elements of the page with refs. The result is a JSON object {count, url, elements}; use the refs from elements with the action tools. Refs are invalidated by navigation or reload, so call this again after such a change.","inputSchema":{"type":"object","properties":{}}},
 {"name":"browser_click","description":"Click an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"button":{"type":"string","enum":["left","right","middle"],"default":"left"},"clickCount":{"type":"integer","default":1}},"required":["ref"]}},
 {"name":"browser_type","description":"Replace and type into an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"text":{"type":"string"},"submit":{"type":"boolean"}},"required":["ref","text"]}},
 {"name":"browser_press_key","description":"Press a key through CDP.","inputSchema":{"type":"object","properties":{"key":{"type":"string"}},"required":["key"]}},
 {"name":"browser_hover","description":"Move the real mouse over an element by ref, without clicking. Use this to open hover-only menus, dropdowns and tooltips.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"}},"required":["ref"]}},
 {"name":"browser_select_option","description":"Choose one or more values in a <select> element by ref. Values matching an option's value or its visible text are accepted.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"values":{"type":"array","items":{"type":"string"},"description":"Option values or visible labels to select"}},"required":["ref","values"]}},
 {"name":"browser_scroll","description":"Scroll the page. Provide ref to scroll that element into view, or x/y to scroll to coordinates, or down/up as a page count. Returns a snapshot when snapshot is true.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"x":{"type":"integer"},"y":{"type":"integer"},"down":{"type":"integer","description":"Pages to scroll down"},"up":{"type":"integer","description":"Pages to scroll up"},"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_wait_for","description":"Wait until a condition holds: text appears on the page, an element matching a selector exists, the page URL matches, or the page finishes loading. Returns immediately with ok=true or raises on timeout.","inputSchema":{"type":"object","properties":{"type":{"type":"string","enum":["text","selector","url","load","gone"],"default":"text"},"value":{"type":"string","description":"Text, CSS selector or URL fragment depending on type"},"timeout":{"type":"number","description":"Timeout in milliseconds","default":10000}},"required":[]}},
 {"name":"browser_get_text","description":"Return readable text of the current page, or of one element by ref. Saves writing JavaScript just to read content.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"maxLength":{"type":"integer","default":20000}}}},
 {"name":"browser_tabs","description":"List, select, or close tabs.","inputSchema":{"type":"object","properties":{"action":{"type":"string","enum":["list","select","close"],"default":"list"},"index":{"type":"integer"}}}},
 {"name":"browser_back","description":"Go back in the current tab's history.","inputSchema":{"type":"object","properties":{"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_forward","description":"Go forward in the current tab's history.","inputSchema":{"type":"object","properties":{"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_reload","description":"Reload the current tab.","inputSchema":{"type":"object","properties":{"ignoreCache":{"type":"boolean","default":False},"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_cookie","description":"Get, set, or clear cookies for the current page's URL through the Network domain.","inputSchema":{"type":"object","properties":{"action":{"type":"string","enum":["get","set","clear"],"default":"get"},"name":{"type":"string"},"value":{"type":"string"},"domain":{"type":"string"},"path":{"type":"string","default":"/"}},"required":["action"]}},
 {"name":"browser_upload_file","description":"Attach local files to a file input by ref. Paths must be readable by the machine running Chrome.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"paths":{"type":"array","items":{"type":"string"}},"snapshot":{"type":"boolean","default":False}},"required":["ref","paths"]}},
 {"name":"browser_evaluate","description":"Evaluate JavaScript in the page.","inputSchema":{"type":"object","properties":{"function":{"type":"string"},"ref":{"type":"string"}},"required":["function"]}},
 {"name":"browser_take_screenshot","description":"Take a screenshot of the current page. Set fullPage to capture the whole scrollable page instead of the viewport.","inputSchema":{"type":"object","properties":{"fullPage":{"type":"boolean","default":False}}}},
 {"name":"browser_new_tab","description":"Open a page and switch the session to it. With newWindow false (default) the page opens as a tab in the current window; with newWindow true it opens in a new window. Falls back to window.open when the browser refuses Target.createTarget with newWindow:false.","inputSchema":{"type":"object","properties":{"url":{"type":"string","description":"URL to open, defaults to about:blank"},"newWindow":{"type":"boolean","description":"Open in a new window (true) or a tab in the current window (false)","default":False},"background":{"type":"boolean","description":"Do not focus the new target","default":False},"width":{"type":"integer","description":"Window width when newWindow is true"},"height":{"type":"integer","description":"Window height when newWindow is true"}},"required":[]}},
 {"name":"browser_cdp","description":"Send a raw Chrome DevTools Protocol command to the currently selected page target. Use this when the other browser tools do not expose the CDP capability you need. The method is a CDP method such as Runtime.evaluate, Emulation.setDeviceMetricsOverride, Network.setExtraHTTPHeaders, DOM.getDocument, or Page.printToPDF. Params must be the native CDP parameter object. This tool only sends commands to the selected page target and does not start a browser.","inputSchema":{"type":"object","properties":{"method":{"type":"string","description":"Native CDP method, for example Runtime.evaluate"},"params":{"type":"object","description":"Native CDP method parameters"}},"required":["method"]}},
]

class BrowserSession:
    def __init__(self):
        self.browser: CDP | None = None
        self.target: dict | None = None
        # Serializes target selection/reconnection so two concurrent tool calls
        # cannot both tear down and rebuild the page connection.
        self._ready_lock = asyncio.Lock()
        # Ref bookkeeping. Refs are stamped onto DOM nodes as data-abu-ref
        # attributes, so they die together with the document. Tracking the URL and
        # a document marker captured at snapshot time lets a failed ref lookup
        # explain itself ("page changed, snapshot again") instead of surfacing a
        # bare "ref not found".
        self._ref_url: str | None = None
        self._ref_doc_id: int | None = None
        self._ref_count = 0

    async def ready(self):
        async with self._ready_lock:
            log.info("Selecting CDP page target")
            pages = [t for t in await cdp_tabs() if t.get("type") == "page"]
            if not pages:
                log.error("No page target found at CDP endpoint %s:%s", CDP_HOST, CDP_PORT)
                raise RuntimeError("No page target found at the CDP endpoint")
            selected = self.target if self.target in pages else pages[0]
            if not self.browser or self.browser.ws_url != selected.get("webSocketDebuggerUrl"):
                self.target = selected
                log.info("Selected target title=%r url=%r type=%r ws=%s", selected.get("title"), selected.get("url"), selected.get("type"), selected.get("webSocketDebuggerUrl"))
                self.browser = CDP(selected["webSocketDebuggerUrl"])
                await self.browser.connect()
                await self.browser.call("Runtime.enable")
                await self.browser.call("Page.enable")
            return self.browser

    async def browser_cdp(self):
        """CDP connection to the browser-level (non-page) target."""
        ws_url = rebase_ws_url(await cdp_version())
        log.info("Connecting to browser target ws=%s", ws_url)
        conn = CDP(ws_url)
        await conn.connect()
        return conn

    async def new_target(self, args: dict):
        # Always send explicit booleans rather than relying on CDP schema defaults.
        params: dict[str, Any] = {
            "url": args.get("url") or "about:blank",
            "newWindow": bool(args.get("newWindow") or False),
            "background": bool(args.get("background") or False),
        }
        for key in ("width", "height"):
            if args.get(key) is not None:
                params[key] = int(args[key])
        log.info("Target.createTarget params=%s", params)

        target_id = None
        how = "Target.createTarget"
        if params["newWindow"]:
            target_id = await self._create_target(params)
        else:
            # newWindow:false asks Chrome to host the tab in an existing window, but
            # on some Chrome builds (observed on 122) that call fails with
            # "Failed to open new tab - no browser is open" even though a normal
            # window is open. The HTTP /json/new endpoint is not a fix: it has no
            # window affinity and spawns a *separate* window. window.open() from a
            # page in the current window reliably lands the tab in that same window,
            # so use it as the fallback and only then admit defeat.
            try:
                target_id = await self._create_target(params)
            except RuntimeError as e:
                log.warning("Target.createTarget(newWindow=false) failed (%s); "
                            "falling back to window.open in the current window", e)
                target_id = await self._create_target_via_window_open(params)
                how = "window.open"

        log.info("Created target %s via %s", target_id, how)
        if self.browser:
            await self.browser.close()
        self.browser = None
        self.target = None
        pages = [t for t in await cdp_tabs() if t.get("type") == "page"]
        selected = next((t for t in pages if t.get("id") == target_id), None)
        if selected is not None:
            self.target = selected
        await self.ready()
        active = self.target.get("id") if self.target else target_id
        return f"Created target {target_id} (newWindow={params['newWindow']}, via {how}) url={params['url']}\nSelected target: {active}"

    async def _create_target(self, params: dict) -> str:
        conn = await self.browser_cdp()
        try:
            result = await conn.call("Target.createTarget", params)
        finally:
            await conn.close()
        return result["targetId"]

    async def _create_target_via_window_open(self, params: dict) -> str:
        """Open a tab in the current window using window.open from the current page."""
        page = await self.ready()
        before = {t.get("id") for t in await cdp_tabs() if t.get("type") == "page"}
        url = params["url"]
        # userGesture is required: without it the popup is treated as script-initiated
        # and silently blocked, which looks identical to "no window to open in".
        result = await page.call("Runtime.evaluate", {
            "expression": "(() => { const w = window.open(%s, '_blank'); return !!w; })()" % json.dumps(url),
            "returnByValue": True,
            "userGesture": True,
            "awaitPromise": True,
        })
        log.info("window.open dispatched on page result=%s", result.get("result", {}).get("value"))
        # The new target shows up in /json/list shortly after the popup is allowed.
        for _ in range(50):
            await asyncio.sleep(0.1)
            pages = [t for t in await cdp_tabs() if t.get("type") == "page"]
            fresh = [t for t in pages if t.get("id") not in before]
            if fresh:
                created = fresh[-1]
                log.info("window.open created targetId=%s url=%s", created.get("id"), created.get("url"))
                return created["id"]
        raise RuntimeError(
            "Target.createTarget reported 'no browser is open' and window.open did not "
            "produce a new page target (a popup blocker or a non-tabbable window may be "
            "blocking it); retry with newWindow: true"
        )

    async def snapshot(self):
        items = await self.browser.js(SNAPSHOT_JS)
        items = items or []
        # Remember which document produced these refs.
        try:
            self._ref_url = await self.browser.js("location.href")
            self._ref_doc_id = await self._document_marker()
        except Exception:
            self._ref_url, self._ref_doc_id = None, None
        self._ref_count = len(items)
        # Return an object rather than a bare array so callers can see at a glance
        # how many elements are actionable, and what page the refs belong to.
        payload = {
            "count": len(items),
            "url": self._ref_url,
            "elements": items,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    async def _document_marker(self):
        """A value that changes whenever the page navigates.

        Comparing this against the snapshot-time marker distinguishes "the page
        moved on and your refs are stale" from "that ref never existed". The
        marker must stay stable across plain evaluation calls but change on
        navigation, so it combines the URL with a per-document random token that
        SNAPSHOT_JS plants on the document.
        """
        return await self.browser.js(
            "(()=>{const d=document;"
            "if(!d.documentElement.hasAttribute('data-abu-doc')){"
            "d.documentElement.setAttribute('data-abu-doc', String(Math.random()).slice(2));}"
            "return d.location.href + '|' + d.documentElement.getAttribute('data-abu-doc');})()"
        )

    async def explain_stale_ref(self, ref: str) -> str:
        """Build a helpful message for a ref lookup that failed."""
        try:
            current_url = await self.browser.js("location.href")
            current_marker = await self._document_marker()
        except Exception:
            return (f"ref {ref} is not available: the page is navigating or was "
                    f"closed. Call browser_snapshot to get fresh refs.")
        if self._ref_count and (current_url != self._ref_url or current_marker != self._ref_doc_id):
            if current_url != self._ref_url:
                change = f"the page navigated from {self._ref_url!r} to {current_url!r}"
            else:
                change = "the page reloaded or replaced its document"
            return (f"ref {ref} is stale: {change}, so the refs from the previous "
                    f"snapshot no longer exist. Refs never survive navigation, reload or "
                    f"any document replacement. Call browser_snapshot and use the new refs.")
        return (f"ref {ref} not found in the current page. It may have been removed "
                f"or never existed. Call browser_snapshot to list current elements.")

    async def maybe_snapshot(self, args: dict, snapshot_text: str | None = None):
        """Return the full snapshot only when the caller asked for it.

        Every action used to return a full page snapshot (tens of thousands of
        characters on real pages). Actions now return a short confirmation and
        opt into a snapshot via {"snapshot": true}.
        """
        if args.get("snapshot"):
            return await self.snapshot()
        return snapshot_text or "ok"

    async def wait_ready(self, timeout: float = 15.0):
        """Wait for the page to finish loading instead of a fixed sleep.

        The old code slept 250ms after Page.navigate, which raced pages that were
        still at readyState 'interactive' and produced empty snapshots.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                state = await self.browser.js("document.readyState")
            except Exception:
                state = None
            if state == "complete":
                return True
            await asyncio.sleep(0.1)
        log.warning("wait_ready timed out after %.1fs", timeout)
        return False

    async def element_box(self, ref: str):
        """Center coordinates of a ref'd element in CSS pixels, or None."""
        value = await self.browser.js(f"(()=>{{const e={ref_expr(ref)};if(!e)return null;"
                                       "e.scrollIntoView({block:'center',inline:'center'});"
                                       "const r=e.getBoundingClientRect();"
                                       "return {x:r.left+r.width/2,y:r.top+r.height/2,w:r.width,h:r.height};})()")
        if not value:
            raise RuntimeError(await self.explain_stale_ref(ref))
        return value

    async def mouse_click(self, ref: str, button: str = "left", click_count: int = 1):
        """Click through Input.dispatchMouseEvent so real mouse handlers fire."""
        box = await self.element_box(ref)
        for evt in ("mousePressed", "mouseReleased"):
            await self.browser.call("Input.dispatchMouseEvent", {
                "type": evt, "x": box["x"], "y": box["y"],
                "button": button, "clickCount": click_count,
            })
        return True

    async def key(self, key: str):
        await self.browser.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key})
        await self.browser.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key})

    async def navigate_history(self, delta: int, args: dict):
        hist = await self.browser.call("Page.getNavigationHistory", {})
        entries, idx = hist.get("entries", []), hist.get("currentIndex", 0)
        target = idx + delta
        if target < 0 or target >= len(entries):
            raise RuntimeError("no history entry in that direction")
        await self.browser.call("Page.navigateToHistoryEntry", {"entryId": entries[target]["id"]})
        await self.wait_ready(10)
        return await self.maybe_snapshot(
            args, f"navigated to {entries[target].get('url')}; "
                  f"previous refs are stale, call browser_snapshot again")

    async def wait_for(self, args: dict):
        kind = args.get("type") or "text"
        value = args.get("value")
        timeout_ms = float(args.get("timeout") or 10000)
        deadline = asyncio.get_event_loop().time() + timeout_ms / 1000.0
        check_js = {
            "text": "(() => document.body ? document.body.innerText.includes(%s) : false)()" % json.dumps(value or ""),
            "selector": "(() => !!document.querySelector(%s))()" % json.dumps(value or ""),
            "gone": "(() => !document.querySelector(%s))()" % json.dumps(value or ""),
            "url": "(() => location.href.includes(%s))()" % json.dumps(value or ""),
            "load": "(() => document.readyState === 'complete')()",
        }
        if kind not in check_js:
            raise RuntimeError(f"unknown wait_for type: {kind}")
        if kind not in ("load",) and not value:
            raise RuntimeError(f"wait_for type={kind} requires a value")
        last_error = None
        while asyncio.get_event_loop().time() < deadline:
            try:
                if await self.browser.js(check_js[kind]):
                    return f"ok: {kind} {value or ''} satisfied".strip()
            except Exception as e:
                last_error = e  # navigation in flight can invalidate the context
            await asyncio.sleep(0.15)
        raise RuntimeError(
            f"wait_for timed out after {timeout_ms:.0f}ms: {kind} {value or ''}"
            + (f" (last error: {last_error})" if last_error else "")
        )

    async def get_text(self, args: dict):
        limit = int(args.get("maxLength") or 20000)
        if args.get("ref"):
            if not await self.browser.js(f"(()=>!!{ref_expr(args['ref'])})()"):
                raise RuntimeError(await self.explain_stale_ref(args["ref"]))
            expr = (f"(()=>{{const e={ref_expr(args['ref'])};return (e.innerText||e.value||e.textContent||'').trim();}})()")
        else:
            expr = "(() => document.body ? document.body.innerText : '')()"
        value = await self.browser.js(expr) or ""
        if len(value) > limit:
            return value[:limit] + f"\n…[truncated, {len(value)} chars total]"
        return value

    async def scroll(self, args: dict):
        if args.get("ref"):
            if not await self.browser.js(f"(()=>!!{ref_expr(args['ref'])})()"):
                raise RuntimeError(await self.explain_stale_ref(args["ref"]))
            await self.browser.js(f"(()=>{{const e={ref_expr(args['ref'])};e.scrollIntoView({{block:'center'}});return true}})()")
        elif args.get("down") or args.get("up"):
            pages = int(args.get("down") or 0) - int(args.get("up") or 0)
            await self.browser.js(f"window.scrollBy(0, window.innerHeight * {pages}); true")
        else:
            x = int(args.get("x") or 0)
            y = int(args.get("y") or 0)
            await self.browser.js(f"window.scrollTo({x}, {y}); true")
        await asyncio.sleep(0.15)
        pos = await self.browser.js("({x: Math.round(window.scrollX), y: Math.round(window.scrollY)})")
        return await self.maybe_snapshot(args, f"scrolled to {pos}")

    async def select_option(self, args: dict):
        ref, values = args["ref"], args["values"]
        if not await self.browser.js(f"(()=>!!{ref_expr(ref)})()"):
            raise RuntimeError(await self.explain_stale_ref(ref))
        result = await self.browser.js(
            "(()=>{const e=" + ref_expr(ref) + ";"
            "if(e.tagName!=='SELECT')throw new Error('not a select: '+e.tagName);"
            "const want=" + json.dumps(values) + ";const picked=[];"
            "for(const o of e.options){if(want.includes(o.value)||want.includes((o.text||'').trim())){o.selected=true;picked.push(o.value);}}"
            "if(!picked.length)throw new Error('no option matched: '+JSON.stringify(want));"
            "e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));"
            "return {selected:Array.from(e.selectedOptions).map(o=>o.value)};})()"
        )
        return await self.maybe_snapshot(args, "selected " + json.dumps(result, ensure_ascii=False))

    async def cookies(self, args: dict):
        action = args.get("action") or "get"
        urls = await self.browser.js("location.href")
        if action == "get":
            result = await self.browser.call("Network.getCookies", {"urls": [urls]})
            return json.dumps(result.get("cookies", []), ensure_ascii=False, indent=2)
        if action == "set":
            if not args.get("name"):
                raise RuntimeError("browser_cookie set requires name")
            params: dict[str, Any] = {
                "name": args["name"],
                "value": args.get("value") or "",
                "path": args.get("path") or "/",
                "url": urls,
            }
            if args.get("domain"):
                params["domain"] = args["domain"]
                params.pop("url", None)
            await self.browser.call("Network.setCookie", params)
            return f"cookie set: {args['name']}"
        if action == "clear":
            await self.browser.call("Network.clearBrowserCookies", {})
            return "cookies cleared"
        raise RuntimeError(f"unknown browser_cookie action: {action}")

    async def upload_file(self, args: dict):
        ref, paths = args["ref"], args["paths"]
        doc = await self.browser.call("DOM.getDocument", {"depth": -1, "pierce": True})
        node = await self.browser.call("DOM.querySelector", {
            "nodeId": doc["root"]["nodeId"],
            "selector": f'[data-abu-ref="{ref}"]',
        })
        node_id = node.get("nodeId")
        if not node_id:
            raise RuntimeError(await self.explain_stale_ref(ref))
        await self.browser.call("DOM.setFileInputFiles", {"nodeId": node_id, "files": paths})
        return await self.maybe_snapshot(args, f"attached {len(paths)} file(s) to {ref}")

    async def screenshot(self, args: dict):
        params: dict[str, Any] = {"format": "png"}
        if args.get("fullPage"):
            metrics = await self.browser.call("Page.getLayoutMetrics", {})
            size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
            width = int(size.get("width") or 0)
            height = int(size.get("height") or 0)
            if width and height:
                params["clip"] = {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}
                params["captureBeyondViewport"] = True
        data = (await self.browser.call("Page.captureScreenshot", params))["data"]
        return {"type": "image", "data": data, "mimeType": "image/png"}

    async def call_tool(self, name: str, args: dict):
        b = await self.ready()
        if name == "browser_navigate":
            await b.call("Page.navigate", {"url": args["url"]})
            await self.wait_ready()
            # The returned snapshot carries fresh refs for the new document, so tell
            # the caller explicitly that any previously held refs are dead.
            return await self.snapshot()
        if name == "browser_snapshot":
            return await self.snapshot()
        if name == "browser_click":
            ref = args["ref"]
            button = args.get("button") or "left"
            click_count = int(args.get("clickCount") or 1)
            try:
                await self.mouse_click(ref, button, click_count)
                detail = f"clicked {ref} (real mouse, {button})"
            except RuntimeError as e:
                # Fall back to a DOM click for elements with no layout box
                # (e.g. an element in a collapsed container). A stale ref cannot be
                # fixed by a retry, so surface the explanatory message instead.
                log.warning("real mouse click on %s failed (%s); trying DOM click", ref, e)
                ok = await b.js(f"(()=>{{let e={ref_expr(ref)};return !!e}})()")
                if not ok:
                    raise RuntimeError(await self.explain_stale_ref(ref)) from e
                await b.js(f"(()=>{{let e={ref_expr(ref)};e.click();return true}})()")
                detail = f"clicked {ref} (DOM fallback)"
            return await self.maybe_snapshot(args, detail)
        if name == "browser_type":
            ref = args["ref"]
            if not await b.js(f"(()=>!!{ref_expr(ref)})()"):
                raise RuntimeError(await self.explain_stale_ref(ref))
            target_expr = ref_expr(ref)
            await b.js(f"(()=>{{let e={target_expr};e.focus();if('value' in e)e.value='';e.dispatchEvent(new Event('input',{{bubbles:true}}));return true}})()")
            await b.call("Input.insertText", {"text": args["text"]})
            if args.get("submit"):
                await self.key("Enter")
            return await self.maybe_snapshot(args, f"typed into {args['ref']}")
        if name == "browser_press_key":
            await self.key(args["key"])
            return await self.maybe_snapshot(args, f"pressed {args['key']}")
        if name == "browser_hover":
            box = await self.element_box(args["ref"])
            await b.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": box["x"], "y": box["y"]})
            await asyncio.sleep(0.15)
            return await self.maybe_snapshot(args, f"hovered {args['ref']}")
        if name == "browser_select_option":
            return await self.select_option(args)
        if name == "browser_scroll":
            return await self.scroll(args)
        if name == "browser_wait_for":
            return await self.wait_for(args)
        if name == "browser_get_text":
            return await self.get_text(args)
        if name == "browser_back":
            return await self.navigate_history(-1, args)
        if name == "browser_forward":
            return await self.navigate_history(1, args)
        if name == "browser_reload":
            await b.call("Page.reload", {"ignoreCache": bool(args.get("ignoreCache"))})
            await self.wait_ready()
            return await self.maybe_snapshot(
                args, "reloaded; all previous refs are now stale, call browser_snapshot again")
        if name == "browser_cookie":
            return await self.cookies(args)
        if name == "browser_upload_file":
            return await self.upload_file(args)
        if name == "browser_tabs":
            ts = [t for t in await cdp_tabs() if t.get("type") == "page"]
            action = args.get("action", "list")
            if action == "select":
                index = args.get("index")
                if index is None or not 0 <= int(index) < len(ts):
                    raise RuntimeError(f"tab index out of range: {index} (have {len(ts)} tabs)")
                self.target = ts[int(index)]
                if self.browser:
                    await self.browser.close()
                self.browser = None
                await self.ready()
                ts = [t for t in await cdp_tabs() if t.get("type") == "page"]
            elif action == "close":
                index = args.get("index")
                if index is None or not 0 <= int(index) < len(ts):
                    raise RuntimeError(f"tab index out of range: {index} (have {len(ts)} tabs)")
                victim = ts[int(index)]
                conn = await self.browser_cdp()
                try:
                    await conn.call("Target.closeTarget", {"targetId": victim["id"]})
                finally:
                    await conn.close()
                if self.target and self.target.get("id") == victim["id"]:
                    if self.browser:
                        await self.browser.close()
                    self.browser = None
                    self.target = None
                ts = [t for t in await cdp_tabs() if t.get("type") == "page"]
            return "\n".join(f"{i}: {t.get('title')} {t.get('url')}" for i, t in enumerate(ts))
        if name == "browser_evaluate":
            fn, arg = args["function"], (ref_expr(args["ref"]) if args.get("ref") else "undefined")
            value = await b.js(f"(async()=>{{let f=({fn});return typeof f==='function'?await f({arg}):f}})()")
            return json.dumps(value, ensure_ascii=False)
        if name == "browser_take_screenshot":
            return await self.screenshot(args)
        if name == "browser_new_tab":
            return await self.new_target(args)
        if name == "browser_cdp":
            method = args.get("method")
            params = args.get("params") or {}
            if not isinstance(method, str) or not method or "." not in method:
                raise RuntimeError("browser_cdp method must be a non-empty CDP method such as Runtime.evaluate")
            if not isinstance(params, dict):
                raise RuntimeError("browser_cdp params must be a JSON object")
            log.info("Raw CDP command target=%s method=%s params=%s", self.target.get("id") if self.target else None, method, params)
            result = await b.call(method, params)
            log.info("Raw CDP command completed method=%s result_keys=%s", method, list(result) if isinstance(result, dict) else type(result).__name__)
            return json.dumps(result, ensure_ascii=False, indent=2)
        raise RuntimeError("unknown tool " + name)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        if self.browser:
            await self.browser.close()

class MCP:
    def __init__(self):
        self.sessions: dict[str, BrowserSession] = {}

    async def dispatch(self, request: dict, session: BrowserSession | None):
        method, params = request.get("method"), request.get("params") or {}
        if method == "initialize":
            return {"protocolVersion": PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "browser-use-cdp", "title": "Browser Use CDP", "version": "0.1.0"},
                    "instructions": "Call browser_snapshot first. Use returned refs such as e1 with action tools."}
        if method == "notifications/initialized" or method == "ping":
            return {} if method == "ping" else None
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            if session is None:
                raise RuntimeError("MCP session is not initialized")
            text = await session.call_tool(params["name"], params.get("arguments") or {})
            content = [text] if isinstance(text, dict) and text.get("type") == "image" else [{"type": "text", "text": str(text)}]
            return {"content": content}
        raise RuntimeError("method not found: " + str(method))

mcp = MCP()

def rpc_response(request: dict, result: Any = None, error: dict | None = None):
    out = {"jsonrpc": "2.0", "id": request.get("id")}
    out["error" if error else "result"] = error or result
    return out

async def http_mcp(request: web.Request):
    request_id = uuid.uuid4().hex[:8]
    log.info("MCP request id=%s method=%s path=%s remote=%s content_type=%s accept=%s session=%s", request_id, request.method, request.path, request.remote, request.headers.get("Content-Type"), request.headers.get("Accept"), request.headers.get("Mcp-Session-Id"))
    if request.method == "DELETE": 
        sid = request.headers.get("Mcp-Session-Id")
        if sid: mcp.sessions.pop(sid, None)
        return web.Response(status=200)
    if request.method != "POST":
        return web.Response(status=405, headers={"Allow": "POST, DELETE"}, text="MCP uses POST")
    try:
        raw = await request.read()
        log.debug("MCP request id=%s body=%s", request_id, raw[:4000])
        body = json.loads(raw)
        if isinstance(body, list):
            return web.json_response([await one_rpc(x, request) for x in body])
        response = await one_rpc(body, request)
        response_kind = "notification" if response is None else ("error" if "error" in response else "result")
        log.info("MCP request id=%s rpc=%s response_kind=%s response_code=%s", request_id, body.get("method"), response_kind, response.get("error", {}).get("code") if isinstance(response, dict) and "error" in response else 200)
        if response is None: return web.Response(status=202)
        # web.json_response sets Content-Type itself. Passing Content-Type again
        # through headers makes aiohttp reject the response.
        headers = {}
        if body.get("method") == "initialize":
            sid = uuid.uuid4().hex
            mcp.sessions[sid] = BrowserSession()
            headers["Mcp-Session-Id"] = sid
        return web.json_response(response, headers=headers)
    except Exception as e:
        log.error("MCP request id=%s failed: %s", request_id, e, exc_info=True)
        return web.json_response({"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":str(e)}}, status=400)

async def one_rpc(body: dict, request: web.Request):
    log.info("RPC method=%s id=%r", body.get("method"), body.get("id"))
    sid = request.headers.get("Mcp-Session-Id")
    session = mcp.sessions.get(sid) if sid else None
    try: return None if body.get("id") is None else rpc_response(body, await mcp.dispatch(body, session))
    except Exception as e:
        log.error("RPC method=%s rejected error_type=%s error=%s", body.get("method"), type(e).__name__, e, exc_info=True)
        return rpc_response(body, error={"code":-32000,"message":str(e)})

async def main():
    log.info("Starting browser-use-cdp python=%s platform=%s cwd=%s CDP=%s:%s MCP=http://%s:%s/mcp", sys.executable, platform.platform(), os.getcwd(), CDP_HOST, CDP_PORT, MCP_HOST, MCP_PORT)
    log.info("Important: CDP_HOST/CDP_PORT must be reachable from this Python process; 127.0.0.1 means the machine running Python, not necessarily WSL/Docker/Windows host")
    app = web.Application()
    app.router.add_route("*", "/mcp", http_mcp)
    app.router.add_get("/health", lambda _: web.json_response({"ok": True, "cdp": f"{CDP_HOST}:{CDP_PORT}"}))
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, MCP_HOST, MCP_PORT).start()
    await asyncio.Event().wait()

if __name__ == "__main__": asyncio.run(main())
