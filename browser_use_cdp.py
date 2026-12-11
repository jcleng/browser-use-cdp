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

    async def call(self, method: str, params: dict | None = None, session_id: str | None = None):
        async with self._lock:
            self.seq += 1
            ident = self.seq
            payload: dict[str, Any] = {"id": ident, "method": method, "params": params or {}}
            # Flattened sessions: commands addressed to an attached target (an
            # out-of-process iframe, for example) carry its sessionId at the top
            # level, and so do their replies.
            if session_id:
                payload["sessionId"] = session_id
            await self.ws.send_str(json.dumps(payload))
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

    @staticmethod
    def exception_message(details: dict) -> str:
        """Best readable text from CDP exceptionDetails.

        Chrome sets `text` to the useless literal "Uncaught" for a thrown Error;
        the real message lives on `exception.description` (or nested in
        `exception.preview.properties` for objects).
        """
        message = details.get("text") or ""
        exception = details.get("exception") or {}
        detail = exception.get("description") or ""
        if not detail:
            for prop in (exception.get("preview") or {}).get("properties") or []:
                if prop.get("name") == "message":
                    detail = prop.get("value") or ""
                    break
        if detail and detail not in message:
            return f"{message}: {detail}" if message else detail
        return message or "JavaScript evaluation failed"

    async def js(self, expression: str):
        result = await self.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        })
        if "exceptionDetails" in result:
            raise RuntimeError(self.exception_message(result["exceptionDetails"]))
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
    """An expression resolving a ref to its element, searching nested
    same-origin frames too.

    Elements inside a same-origin iframe are stamped on that frame's document, so
    a plain document.querySelector in the top document would miss them. The
    lookup therefore walks same-origin iframe documents as a fallback; access to a
    cross-origin document throws and is simply skipped.
    """
    selector = json.dumps(f"[data-abu-ref={split_ref(ref)[1]}]")
    return (
        "(()=>{const sel=" + selector + ";"
        "const hit=e=>e&&e.isConnected?e:null;"
        "let found=hit(document.querySelector(sel));if(found)return found;"
        "const queue=[document];const seen=new Set();"
        "while(queue.length){const d=queue.shift();if(!d||seen.has(d))continue;seen.add(d);"
        "for(const f of d.querySelectorAll('iframe,frame')){"
        "let doc=null;try{doc=f.contentDocument;}catch(_){doc=null;}"
        "if(!doc)continue;"
        "const el=hit(doc.querySelector(sel));if(el)return el;"
        "queue.push(doc);}}"
        "return null;})()"
    )

def shorten_frame_url(url: str, limit: int = 120) -> str:
    """Shorten a frame URL for display by eliding its middle with "...".

    Stripe (and many payment SDKs) put their whole configuration in the URL
    fragment, which produced ~1.7KB per element. Truncating the tail loses the
    part that usually distinguishes two frames (an id or a script hash), so the
    head *and* the tail are kept and only the middle is dropped.
    """
    if len(url) <= limit:
        return url
    if limit < 12:
        return url[:limit]
    ellipsis = "..."
    room = limit - len(ellipsis)
    head = room * 2 // 3
    tail = room - head
    return url[:head] + ellipsis + url[-tail:] if tail > 0 else url[:limit]


def unique_short_urls(urls: dict[str, str], limit: int = 120) -> dict[str, str]:
    """Shorten a mapping of alias -> URL while keeping distinct URLs distinct.

    Eliding the middle can still collide when several frames share both a long
    prefix and a long suffix (identical hcaptcha script URLs). When that happens
    the alias is appended so every entry stays unambiguous.
    """
    short = {alias: shorten_frame_url(url, limit) for alias, url in urls.items()}
    seen: dict[str, list[str]] = {}
    for alias, s in short.items():
        seen.setdefault(s, []).append(alias)
    for s, aliases in seen.items():
        if len(aliases) > 1:
            # Same visible text for different frames: disambiguate by alias.
            for alias in aliases:
                short[alias] = f"{s} [{alias}]"
    return short

def split_ref(ref: str) -> tuple[str | None, str]:
    """Split a ref into (frame alias, local ref).

    Main-frame refs stay bare ("e5"). Refs inside cross-origin frames are
    prefixed with the frame alias ("f2e5") so actions can be routed to the right
    execution context; the local ref used inside that frame is "e5".
    """
    head, sep, tail = ref.partition("e")
    if sep and head.startswith("f") and head[1:].isdigit():
        return head, "e" + tail
    return None, ref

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
  // Modern apps (and Stripe Elements in particular) nest inputs 20+ levels deep,
  // so the depth cap has to be generous. A total element cap keeps huge pages
  // from producing an unusable result.
  const MAX_DEPTH = 40, MAX_ITEMS = 800;
  const INTERACTIVE = {A:1,BUTTON:1,INPUT:1,TEXTAREA:1,SELECT:1,OPTION:1,LABEL:1,SUMMARY:1};
  const ROLES = {A:'link',BUTTON:'button',INPUT:'textbox',TEXTAREA:'textbox',SELECT:'combobox'};
  function txt(v){ return typeof v === 'string' ? v.trim().replace(/\s+/g,' ') : ''; }
  function visible(e){
    const rects = e.getClientRects && e.getClientRects();
    if (!rects || !rects.length) return false;
    const s = getComputedStyle(e);
    if (s.visibility === 'hidden' || s.display === 'none') return false;
    if (s.opacity !== '0') return true;
    // opacity:0 is a common trick for stylish checkboxes/radios/switches: the real
    // input keeps its layout box and stays clickable while a sibling span draws the
    // visual. Dropping these made the input unreachable, e.g. Stripe's terms
    // consent checkbox. Keep them when they still occupy space and are enabled.
    if (e.disabled) return false;
    const box = e.getBoundingClientRect();
    if (!box.width || !box.height) return false;
    // Element must not be hidden by a collapsed ancestor.
    const target = e.offsetParent || e.getBoundingClientRect().width > 0;
    return !!target;
  }
  // display: none removes the box entirely; such a control cannot be clicked at
  // all until its container is revealed, and listing it invites an impossible
  // ref. visibility:hidden and opacity:0 keep the box, so they stay listed.
  function boxless(e){
    return (!e.getClientRects || !e.getClientRects().length)
      || getComputedStyle(e).display === 'none';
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
    if (!e || seen.has(e) || depth > MAX_DEPTH || out.length >= MAX_ITEMS) return; seen.add(e);
    const role = (e.getAttribute && e.getAttribute('role')) || ROLES[e.tagName] || '';
    const interactive = INTERACTIVE[e.tagName] || (e.hasAttribute && e.hasAttribute('onclick'))
      || (e.getAttribute && e.getAttribute('tabindex') !== null);
    const vis = visible(e) || boxless(e);
    if((role || interactive) && vis){
      const name = nameOf(e).slice(0,160);
      const effectiveRole = role || e.tagName.toLowerCase();
      // presentational containers with no accessible name carry no actionable
      // information; listing them only pads the snapshot.
      if(effectiveRole === 'presentation' && !name) {
        for(const c of e.children || []) walk(c, depth+1);
        return;
      }
      const ref = 'e' + (++n);
      e.setAttribute('data-abu-ref', ref);
      const item = {ref, role: effectiveRole, name};
      if (!visible(e)) item.hidden = true;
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
    // Recurse into same-origin iframes. Cross-origin frames throw on
    // contentDocument access and are collected separately over CDP.
    if (e.tagName === 'IFRAME' || e.tagName === 'FRAME') {
      let doc = null;
      try { doc = e.contentDocument; } catch (_) { doc = null; }
      if (doc && doc.body) walk(doc.body, depth+1);
      return;
    }
    for(const c of e.children || []) walk(c, depth+1);
  }
  // Stamp a per-document token so a stale-ref check can prove the document was
  // replaced. It must be planted at snapshot time on the document the refs come
  // from; planting it later can land on a newer document and make stale refs
  // look valid.
  const docToken = String(Math.random()).slice(2);
  document.documentElement.setAttribute('data-abu-doc', docToken);
  walk(document.body);
  return out;
})()'''

TOOLS = [
 {"name":"browser_navigate","description":"Navigate the current tab.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"url":{"type":"string"}},"required":["url"]}},
 {"name":"browser_snapshot","description":"Return the actionable elements of a page with refs, including elements inside same-origin and cross-origin iframes. The result is a JSON object {count, url, elements} and, when the page has cross-origin frames, a frames map of alias -> frame URL. Elements inside a cross-origin frame carry a frame field and a prefixed ref such as f2e5; pass that ref unchanged to the action tools, which route it back to the right frame. Pass tabId to read a specific tab without changing which tab the other tools act on; omit it to read the currently selected tab. Refs are invalidated by navigation or reload, so call this again after such a change.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to read, as returned by browser_tabs. Omit to use the currently selected tab."}}}},
 {"name":"browser_click","description":"Click an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"button":{"type":"string","enum":["left","right","middle"],"default":"left"},"clickCount":{"type":"integer","default":1}},"required":["ref"]}},
 {"name":"browser_type","description":"Replace and type into an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"text":{"type":"string"},"submit":{"type":"boolean"}},"required":["ref","text"]}},
 {"name":"browser_press_key","description":"Press a key through CDP.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"key":{"type":"string"}},"required":["key"]}},
 {"name":"browser_hover","description":"Move the real mouse over an element by ref, without clicking. Use this to open hover-only menus, dropdowns and tooltips.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"}},"required":["ref"]}},
 {"name":"browser_select_option","description":"Choose one or more values in a <select> element by ref. Values matching an option's value or its visible text are accepted.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"values":{"type":"array","items":{"type":"string"},"description":"Option values or visible labels to select"}},"required":["ref","values"]}},
 {"name":"browser_scroll","description":"Scroll the page. Provide ref to scroll that element into view, or x/y to scroll to coordinates, or down/up as a page count. Returns a snapshot when snapshot is true.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"ref":{"type":"string"},"x":{"type":"integer"},"y":{"type":"integer"},"down":{"type":"integer","description":"Pages to scroll down"},"up":{"type":"integer","description":"Pages to scroll up"},"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_wait_for","description":"Wait until a condition holds: text appears on the page, an element matching a selector exists, the page URL matches, or the page finishes loading. Returns immediately with ok=true or raises on timeout.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"type":{"type":"string","enum":["text","selector","url","load","gone"],"default":"text"},"value":{"type":"string","description":"Text, CSS selector or URL fragment depending on type"},"timeout":{"type":"number","description":"Timeout in milliseconds","default":10000}},"required":[]}},
 {"name":"browser_get_text","description":"Return readable text of the current page, or of one element by ref. Saves writing JavaScript just to read content.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"ref":{"type":"string"},"maxLength":{"type":"integer","default":20000}}}},
 {"name":"browser_tabs","description":"List, select, or close tabs. list returns one line per tab as '<index>: <id> <title> <url>'; the id is what browser_snapshot accepts as tabId.","inputSchema":{"type":"object","properties":{"action":{"type":"string","enum":["list","select","close"],"default":"list"},"index":{"type":"integer"},"tabId":{"type":"string","description":"Tab id to select, as returned by list. Preferred over index because indexes shift."}}}},
 {"name":"browser_back","description":"Go back in the current tab's history.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_forward","description":"Go forward in the current tab's history.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_reload","description":"Reload the current tab.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"ignoreCache":{"type":"boolean","default":False},"snapshot":{"type":"boolean","default":False}}}},
 {"name":"browser_cookie","description":"Get, set, or clear cookies for the current page's URL through the Network domain.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"action":{"type":"string","enum":["get","set","clear"],"default":"get"},"name":{"type":"string"},"value":{"type":"string"},"domain":{"type":"string"},"path":{"type":"string","default":"/"}},"required":["action"]}},
 {"name":"browser_upload_file","description":"Attach local files to a file input by ref. Paths must be readable by the machine running Chrome.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"paths":{"type":"array","items":{"type":"string"}},"snapshot":{"type":"boolean","default":False}},"required":["ref","paths"]}},
 {"name":"browser_evaluate","description":"Evaluate JavaScript in the page.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"function":{"type":"string"},"ref":{"type":"string"}},"required":["function"]}},
 {"name":"browser_take_screenshot","description":"Take a screenshot of the current page. Set fullPage to capture the whole scrollable page instead of the viewport.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"fullPage":{"type":"boolean","default":False}}}},
 {"name":"browser_new_tab","description":"Open a page and switch the session to it. With newWindow false (default) the page opens as a tab in the current window; with newWindow true it opens in a new window. Falls back to window.open when the browser refuses Target.createTarget with newWindow:false.","inputSchema":{"type":"object","properties":{"url":{"type":"string","description":"URL to open, defaults to about:blank"},"newWindow":{"type":"boolean","description":"Open in a new window (true) or a tab in the current window (false)","default":False},"background":{"type":"boolean","description":"Do not focus the new target","default":False},"width":{"type":"integer","description":"Window width when newWindow is true"},"height":{"type":"integer","description":"Window height when newWindow is true"}},"required":[]}},
 {"name":"browser_cdp","description":"Send a raw Chrome DevTools Protocol command to the currently selected page target. Use this when the other browser tools do not expose the CDP capability you need. The method is a CDP method such as Runtime.evaluate, Emulation.setDeviceMetricsOverride, Network.setExtraHTTPHeaders, DOM.getDocument, or Page.printToPDF. Params must be the native CDP parameter object. This tool only sends commands to the selected page target and does not start a browser.","inputSchema":{"type":"object","properties":{"tabId":{"type":"string","description":"Target id of the tab to act on, as returned by browser_tabs. Omit to use the currently selected tab."},"method":{"type":"string","description":"Native CDP method, for example Runtime.evaluate"},"params":{"type":"object","description":"Native CDP method parameters"}},"required":["method"]}},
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
        self._ref_doc_id: str | None = None
        self._prev_ref_url: str | None = None
        self._prev_ref_doc_id: str | None = None
        self._ref_count = 0
        # Cross-origin iframe support. Same-origin frames are walked by SNAPSHOT_JS
        # directly; cross-origin ones are only reachable over CDP, so each gets an
        # isolated world whose executionContextId refs are prefixed with f<N>
        # (e.g. f2e5). Cleared on every snapshot.
        self._frame_contexts: dict[str, int] = {}
        self._frame_urls: dict[str, str] = {}
        # Out-of-process iframes are separate targets: they are reached through an
        # attached flatten session on a browser-level connection, keyed by alias.
        self._frame_sessions: dict[str, dict[str, str]] = {}
        self._browser_conn: CDP | None = None

    async def _resolve_tab(self, tab_id: str):
        pages = [t for t in await cdp_tabs() if t.get("type") == "page"]
        match = next((t for t in pages if t.get("id") == tab_id), None)
        if match is None:
            known = ", ".join(str(t.get("id")) for t in pages) or "none"
            raise RuntimeError(
                f"no page tab with id {tab_id!r}. Open tabs: {known}. "
                f"Use browser_tabs with action list to get current ids."
            )
        return match

    async def act_on_tab(self, tab_id: str, action):
        """Run an action against a specific tab, then restore the selection.

        Used by the page-level tools when the caller passes tabId. BrowserSession
        is per MCP session, so swapping self.target here only affects this caller.
        The previous target is restored even if the action raises, so a failing
        call cannot silently retarget the session.

        Note: this does not hold _ready_lock itself, because ready() takes it; the
        swap is deliberately serialized by the caller (one tool call at a time).
        """
        await self._resolve_tab(tab_id)
        previous_id = self.target.get("id") if self.target else None
        if previous_id == tab_id:
            return await action()
        original = self.target
        try:
            self.target = await self._resolve_tab(tab_id)
            if self.browser:
                await self.browser.close()
            self.browser = None
            await self.ready()
            return await action()
        finally:
            # Restore whatever the session was pointing at before this call.
            self.target = original
            if self.browser:
                await self.browser.close()
            self.browser = None
            if original is not None:
                try:
                    await self.ready()
                except Exception as e:
                    log.warning("could not restore previous tab: %s", e)

    async def ready(self):
        async with self._ready_lock:
            log.info("Selecting CDP page target")
            pages = [t for t in await cdp_tabs() if t.get("type") == "page"]
            if not pages:
                log.error("No page target found at CDP endpoint %s:%s", CDP_HOST, CDP_PORT)
                raise RuntimeError("No page target found at the CDP endpoint")
            # Match by id: dict identity is unreliable once /json/list fields change.
            current_id = self.target.get("id") if self.target else None
            selected = next((t for t in pages if t.get("id") == current_id), pages[0])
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

    async def _browser_connection(self):
        """A persistent browser-level connection, used to attach OOPIF targets."""
        if self._browser_conn is None or self._browser_conn.ws is None:
            self._browser_conn = CDP(rebase_ws_url(await cdp_version()))
            await self._browser_conn.connect()
        return self._browser_conn

    async def _detach_frames(self):
        """Drop previously attached out-of-process iframe sessions."""
        if not self._frame_sessions:
            return
        conn = self._browser_conn
        for alias, info in list(self._frame_sessions.items()):
            try:
                if conn is not None and conn.ws is not None:
                    await conn.call("Target.detachFromTarget", {"sessionId": info["sessionId"]})
            except Exception as e:
                log.debug("detach %s failed: %s", alias, e)
        self._frame_sessions.clear()

    async def _collect_frames(self):
        """Enumerate child frames that JS in the top document cannot reach.

        Two mechanisms are needed because Chrome splits frames by process:

        * Same-origin frames share the renderer, so SNAPSHOT_JS already walks
          them through contentDocument. Enumerating them again here would report
          every element twice, so they are skipped.
        * Cross-origin frames are out-of-process (OOPIF) when site isolation is
          on. They do not appear in Page.getFrameTree of the page target; they are
          separate targets that must be attached over a browser-level connection.

        Returns a list of (alias, url) for frames reachable only over CDP.
        """
        found: list[tuple[str, str]] = []
        await self._detach_frames()
        self._frame_contexts.clear()
        self._frame_urls.clear()

        # Frames advertised in the page target's own frame tree (same-process
        # cross-origin frames, e.g. when site isolation is disabled).
        try:
            tree = (await self.browser.call("Page.getFrameTree", {})).get("frameTree", {})
        except Exception as e:
            log.debug("Page.getFrameTree failed: %s", e)
            tree = {}

        main_frame = tree.get("frame", {})
        main_id = main_frame.get("id")

        def origin_of(frame: dict):
            origin = frame.get("securityOrigin")
            if origin:
                return origin
            url = frame.get("url") or ""
            try:
                parts = urlsplit(url)
                return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") else None
            except Exception:
                return None

        main_origin = origin_of(main_frame)
        index = 0

        async def visit(node: dict):
            nonlocal index
            frame = node.get("frame", {})
            for child in node.get("childFrames") or []:
                await visit(child)
            if frame.get("id") and frame.get("id") != main_id:
                url = frame.get("url") or ""
                child_origin = origin_of(frame)
                same_origin = child_origin is not None and child_origin == main_origin
                if not same_origin and not url.startswith("about:"):
                    index += 1
                    alias = f"f{index}"
                    try:
                        world = await self.browser.call("Page.createIsolatedWorld", {
                            "frameId": frame["id"],
                            "worldName": f"abu-{alias}",
                            "grantUniveralAccess": False,
                        })
                        ctx = world.get("executionContextId")
                        if ctx:
                            self._frame_contexts[alias] = ctx
                            self._frame_urls[alias] = url
                            found.append((alias, url))
                    except Exception as e:
                        log.debug("isolated world failed for %s: %s", url, e)

        for child in tree.get("childFrames") or []:
            await visit(child)

        # Out-of-process frames: match the iframe src values visible in the top
        # document against iframe targets exposed by the browser.
        try:
            srcs = await self.browser.js(
                "Array.from(document.querySelectorAll('iframe,frame'))"
                ".map(f=>f.src||'').filter(Boolean)"
            ) or []
        except Exception:
            srcs = []
        if not srcs:
            return found
        try:
            conn = await self._browser_connection()
            infos = (await conn.call("Target.getTargets")).get("targetInfos", [])
        except Exception as e:
            log.debug("Target.getTargets failed: %s", e)
            return found

        # Dedupe by targetId, not by URL: two distinct iframes can share a URL
        # (hcaptcha serves the same script twice), and keying on URL silently
        # dropped the second one and everything inside it.
        already = {info["targetId"] for info in self._frame_sessions.values() if info.get("targetId")}
        for info in infos:
            if info.get("type") != "iframe":
                continue
            url = info.get("url") or ""
            target_id = info.get("targetId") or ""
            if not url or not target_id or target_id in already:
                continue
            if url not in srcs:
                continue
            index += 1
            alias = f"f{index}"
            try:
                attached = await conn.call("Target.attachToTarget", {
                    "targetId": target_id, "flatten": True,
                })
                session_id = attached.get("sessionId")
                if not session_id:
                    continue
                # These sessions only need DOM/Runtime access, not page events.
                await conn.call("Runtime.enable", {}, session_id=session_id)
                self._frame_sessions[alias] = {
                    "sessionId": session_id, "targetId": target_id, "url": url,
                }
                self._frame_urls[alias] = url
                already.add(target_id)
                found.append((alias, url))
            except Exception as e:
                log.debug("attach failed for %s: %s", url, e)

        return found

    async def _js_in_context(self, context_id: int, expression: str):
        """Evaluate an expression inside a specific frame's execution context."""
        result = await self.browser.call("Runtime.evaluate", {
            "expression": expression,
            "contextId": context_id,
            "returnByValue": True,
            "awaitPromise": True,
        })
        if "exceptionDetails" in result:
            raise RuntimeError(CDP.exception_message(result["exceptionDetails"]))
        return result.get("result", {}).get("value")

    async def _js_in_session(self, session_id: str, expression: str):
        """Evaluate an expression inside an attached out-of-process frame."""
        conn = await self._browser_connection()
        result = await conn.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        }, session_id=session_id)
        if "exceptionDetails" in result:
            raise RuntimeError(CDP.exception_message(result["exceptionDetails"]))
        return result.get("result", {}).get("value")

    async def snapshot_tab(self, tab_id: str):
        """Read-only snapshot of a specific tab without changing the selection.

        This opens a short-lived connection to that tab and returns its elements.
        It deliberately does not touch the current session's frame state, so
        polling a background tab cannot disturb refs belonging to the active one.
        Cross-origin iframes are not expanded here: they need attached sessions on
        a long-lived connection, which belongs to the selected tab only.
        """
        pages = [t for t in await cdp_tabs() if t.get("type") == "page"]
        match = next((t for t in pages if t.get("id") == tab_id), None)
        if match is None:
            known = ", ".join(f"{t.get('id')}" for t in pages) or "none"
            raise RuntimeError(
                f"no page tab with id {tab_id!r}. Open tabs: {known}. "
                f"Use browser_tabs with action list to get current ids."
            )
        ws_url = match.get("webSocketDebuggerUrl")
        if not ws_url:
            raise RuntimeError(f"tab {tab_id} has no debugger url (is it discarded?)")

        if self.browser is not None and self.browser.ws_url == ws_url:
            # The requested tab is already the selected one; reuse it.
            return await self.snapshot()

        conn = CDP(ws_url)
        await conn.connect()
        try:
            try:
                items = await conn.js(SNAPSHOT_JS) or []
                url = await conn.js("location.href")
            except Exception as e:
                raise RuntimeError(
                    f"could not read tab {tab_id}: {e}. The tab may be showing a "
                    f"different document or be blocked by the debugger."
                ) from e
        finally:
            await conn.close()

        payload = {
            "count": len(items),
            "url": url,
            "tabId": tab_id,
            "elements": items,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    async def snapshot(self):
        items = await self.browser.js(SNAPSHOT_JS)
        items = items or []

        # Cross-origin frames: snapshot each one and prefix its refs with the frame
        # alias so actions can be routed back (isolated world or attached OOPIF).
        frames = await self._collect_frames()
        for alias, url in frames:
            try:
                if alias in self._frame_sessions:
                    sub = await self._js_in_session(self._frame_sessions[alias]["sessionId"], SNAPSHOT_JS)
                elif alias in self._frame_contexts:
                    sub = await self._js_in_context(self._frame_contexts[alias], SNAPSHOT_JS)
                else:
                    continue
            except Exception as e:
                log.debug("frame snapshot failed for %s (%s): %s", alias, url, e)
                continue
            for item in sub or []:
                inner = item.get("ref", "")
                item["ref"] = f"{alias}{inner}" if inner.startswith("e") else inner
                item["frame"] = alias
                if url:
                    # Frame URLs can carry kilobytes of query parameters (Stripe
                    # Elements puts its whole config in the fragment). Repeat them
                    # per element is pure context waste; the alias -> url map at the
                    # top level keeps one full copy.
                    item["frameUrl"] = shorten_frame_url(url)
                items.append(item)

        # Remember which document produced these refs. `_prev_*` keeps the last
        # *different* document: navigation must stay explainable even after a
        # fresh snapshot has already advanced the ledger, so a ref from any
        # document other than the newest one is stale rather than "not found".
        try:
            new_url = await self.browser.js("location.href")
            new_marker = await self._document_marker()
            if new_marker != self._ref_doc_id:
                self._prev_ref_url, self._prev_ref_doc_id = self._ref_url, self._ref_doc_id
            self._ref_url, self._ref_doc_id = new_url, new_marker
        except Exception:
            self._prev_ref_url, self._prev_ref_doc_id = self._ref_url, self._ref_doc_id
            self._ref_url, self._ref_doc_id = None, None
        self._ref_count = len(items)
        # Return an object rather than a bare array so callers can see at a glance
        # how many elements are actionable, and what page the refs belong to.
        payload = {
            "count": len(items),
            "url": self._ref_url,
            "elements": items,
        }
        if self._frame_urls:
            payload["frames"] = unique_short_urls(
                {a: self._frame_urls[a] for a in sorted(self._frame_urls)}, 90
            )
        return json.dumps(payload, ensure_ascii=False, indent=2)

    async def _document_marker(self):
        """A value that changes whenever the page navigates.

        Comparing this against the snapshot-time marker distinguishes "the page
        moved on and your refs are stale" from "that ref never existed". The
        marker must stay stable across plain evaluation calls but change on
        navigation, so it combines the URL with a token that SNAPSHOT_JS plants on
        the document.

        The token is never planted here. Planting it lazily during a stale-ref
        check would stamp the *new* document with the marker that the *old*
        snapshot recorded if both documents happened to be read under the same
        URL, which silently makes ancient refs look valid.
        """
        return await self.browser.js(
            "(()=>{const d=document;"
            "return d.location.href + '|' + (d.documentElement.getAttribute('data-abu-doc')||'');})()"
        )

    async def explain_stale_ref(self, ref: str) -> str:
        """Build a helpful message for a ref lookup that failed.

        Refs are renumbered on every snapshot, so the server cannot prove which
        document a caller's ref came from. What it does know is whether the
        current document is the same one the newest snapshot described. If not,
        the ref cannot be from that snapshot and is reported as stale. If a
        snapshot has ever replaced a different document in this session, a
        missing ref is *most likely* left over from before that change, and the
        message says so without claiming certainty.
        """
        try:
            current_url = await self.browser.js("location.href")
            current_marker = await self._document_marker()
        except Exception:
            return (f"ref {ref} is not available: the page is navigating or was "
                    f"closed. Call browser_snapshot to get fresh refs.")
        current = current_marker
        if current and self._ref_doc_id and current != self._ref_doc_id:
            previous = self._prev_ref_url or self._ref_url or "an earlier page"
            change = f"the page navigated from {previous!r} to {current_url!r}"
            return (f"ref {ref} is stale: {change}, so the refs from the previous "
                    f"snapshot no longer exist. Refs never survive navigation, reload or "
                    f"any document replacement. Call browser_snapshot and use the new refs.")
        if self._prev_ref_doc_id and self._prev_ref_doc_id != self._ref_doc_id:
            previous = self._prev_ref_url or "an earlier page"
            return (f"ref {ref} is stale: the latest snapshot replaced the document that "
                    f"was at {previous!r}, and refs are renumbered on every snapshot. If "
                    f"this ref was taken before that navigation it no longer exists; call "
                    f"browser_snapshot and use the refs it returns.")
        return (f"ref {ref} not found in the current page. It may have been removed "
                f"or never existed. Call browser_snapshot to list current elements.")

    async def explain_missing_ref(self, ref: str) -> str:
        """Explain a failed lookup that may involve an iframe."""
        alias, _ = split_ref(ref)
        if alias is not None:
            if alias not in self._frame_contexts and alias not in self._frame_sessions:
                return (f"ref {ref} targets frame {alias}, which is not present any more. "
                        f"Child frames are re-enumerated on every snapshot, so a frame that "
                        f"was removed or navigated away cannot be addressed. Call "
                        f"browser_snapshot and use the new refs.")
            url = self._frame_urls.get(alias, "")
            return (f"ref {ref} was not found inside frame {alias} ({url}). The element may "
                    f"have been removed or re-rendered. Call browser_snapshot for the current "
                    f"elements of that frame.")
        return await self.explain_stale_ref(ref)

    async def js_for_ref(self, ref: str, expression: str):
        """Evaluate an expression addressed to a ref, in the ref's own frame.

        Main-frame refs run in the page context. Frame-prefixed refs run inside that
        frame, either in its isolated world (same-process cross-origin frame) or in
        its attached OOPIF session. Callers pass expressions that tolerate a null
        element (they return null/false instead of throwing) so the actionable
        "ref is stale / not found" message comes from explain_missing_ref.
        """
        alias, _ = split_ref(ref)
        if alias is None:
            return await self.browser.js(expression)
        if alias not in self._frame_sessions and alias not in self._frame_contexts:
            # Unknown frame alias: the frame list is rebuilt on every snapshot.
            await self.snapshot()
            if alias not in self._frame_sessions and alias not in self._frame_contexts:
                raise RuntimeError(
                    f"frame {alias} is no longer available (it was removed or the page "
                    f"changed). Call browser_snapshot and use the new refs."
                )
        try:
            if alias in self._frame_sessions:
                return await self._js_in_session(self._frame_sessions[alias]["sessionId"], expression)
            return await self._js_in_context(self._frame_contexts[alias], expression)
        except RuntimeError as e:
            # An element was removed from a live frame while it stayed attached;
            # treat it as a missing ref rather than a raw CDP exception.
            raise RuntimeError(await self.explain_missing_ref(ref)) from e

    async def maybe_snapshot(self, args: dict, snapshot_text: str | None = None):
        """Return the full snapshot only when the caller asked for it.

        Every action used to return a full page snapshot (tens of thousands of
        characters on real pages). Actions now return a short confirmation and
        opt into a snapshot via {"snapshot": true}.
        """
        if args.get("snapshot"):
            return await self.snapshot()
        return snapshot_text or "ok"

    async def wait_ready(self, timeout: float = 15.0, expected_url: str | None = None):
        """Wait for the page to finish loading instead of a fixed sleep.

        The old code slept 250ms after Page.navigate, which raced pages that were
        still at readyState 'interactive' and produced empty snapshots.

        When expected_url is given, the *old* document must be gone before the
        wait can succeed. Page.navigate is asynchronous: the previous document
        still reports readyState 'complete' for a moment after the call, so
        accepting that state would run a snapshot against the page that is being
        left behind. That stale snapshot is what made refs from the previous page
        look current.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                state = await self.browser.js("document.readyState")
                url = await self.browser.js("location.href")
            except Exception:
                state, url = None, None
            if state == "complete" and (expected_url is None or url == expected_url):
                return True
            await asyncio.sleep(0.1)
        log.warning("wait_ready timed out after %.1fs", timeout)
        return False

    async def element_box(self, ref: str):
        """Center coordinates of a ref'd element in CSS pixels of the top viewport.

        getBoundingClientRect() is relative to the element's own frame viewport,
        so every enclosing frame's offset has to be added to reach the top-level
        coordinates Input.dispatchMouseEvent expects. Same-origin frames are
        chained through frameElement from inside the frame's document; a
        cross-origin frame cannot be walked from JS, so its offset is measured
        from the top document instead.
        """
        expr = (f"(()=>{{const e={ref_expr(ref)};if(!e)return null;"
                "e.scrollIntoView({block:'center',inline:'center'});"
                "const r=e.getBoundingClientRect();"
                # Walk out of same-origin frame nesting, adding each frame's offset.
                # The walk must start at the element's *own* window: this script
                # runs in the top frame, where window.frameElement is null, so
                # starting there would miss the iframe offset entirely. frameElement
                # is null at the top window; a cross-origin parent throws and stops
                # the walk, which is what we want here.
                "let ox=0, oy=0, w=(e.ownerDocument&&e.ownerDocument.defaultView)||window;"
                "try { while (w && w.frameElement) {"
                "  const fr = w.frameElement.getBoundingClientRect();"
                "  ox += fr.left; oy += fr.top; w = w.parent; } } catch (_) {}"
                "return {x:r.left+r.width/2+ox,y:r.top+r.height/2+oy,w:r.width,h:r.height};})()")
        value = await self.js_for_ref(ref, expr)
        if not value:
            raise RuntimeError(await self.explain_missing_ref(ref))
        alias, _ = split_ref(ref)
        if alias is not None:
            # A cross-origin frame is a separate target. The coordinates inside
            # it are relative to *its* viewport, and Input events must be sent to
            # that target's session; Chrome does not route page-target mouse
            # events into an out-of-process frame. The offset is therefore only
            # meaningful for same-process frames, where events still cross over.
            if alias not in self._frame_sessions:
                offset = await self._frame_offset(alias)
                if offset:
                    value["x"] += offset[0]
                    value["y"] += offset[1]
        return value

    async def _input_dispatch(self, alias: str | None, method: str, params: dict):
        """Send an Input command to the ref's frame session when it is an OOPIF.

        For an out-of-process iframe, page-target Input events never reach the
        frame, so the command goes to the frame's attached session instead. Its
        coordinates are already in the frame's own viewport for this case.
        """
        if alias is not None and alias in self._frame_sessions:
            conn = await self._browser_connection()
            return await conn.call(method, params, session_id=self._frame_sessions[alias]["sessionId"])
        return await self.browser.call(method, params)

    async def _frame_offset(self, alias: str):
        """Offset of a child frame's viewport inside the top-level viewport."""
        url = self._frame_urls.get(alias, "")
        expr = ("(()=>{const out=[];"
                "const all=document.querySelectorAll('iframe,frame');"
                "for(const f of all){try{const r=f.getBoundingClientRect();"
                "out.push({src:f.src||'', x:r.left, y:r.top});}catch(_){}}"
                "return out;})()")
        try:
            frames = await self.browser.js(expr) or []
        except Exception:
            return None
        # Match on the frame URL when possible; otherwise fall back to the first
        # nested frame, which is correct for the single-frame case.
        if url:
            for f in frames:
                if f.get("src") and (f["src"] == url or url.startswith(f["src"]) or f["src"].startswith(url)):
                    return (f["x"], f["y"])
        if frames:
            return (frames[0]["x"], frames[0]["y"])
        return None

    async def mouse_click(self, ref: str, button: str = "left", click_count: int = 1):
        """Click through Input.dispatchMouseEvent so real mouse handlers fire.

        The sequence is move-then-press-then-release. Starting with mousePressed
        works for plain elements but misses the hit-test the browser performs for
        nested frames and for elements that only become clickable under the
        pointer, so the move comes first. `buttons` is the bitmask CDP expects on
        every event (1 left, 2 right, 4 middle), without it hover state and
        drag/hit-testing on some builds never update.

        An element inside an out-of-process (cross-origin) iframe is clicked
        through that frame's own session: page-target Input events are not routed
        into a separate renderer process.
        """
        box = await self.element_box(ref)
        alias = split_ref(ref)[0]
        mask = {"left": 1, "right": 2, "middle": 4}.get(button, 1)
        for params in (
            {"type": "mouseMoved", "x": box["x"], "y": box["y"], "button": "none", "buttons": 0},
            {"type": "mousePressed", "x": box["x"], "y": box["y"],
             "button": button, "buttons": mask, "clickCount": click_count},
            {"type": "mouseReleased", "x": box["x"], "y": box["y"],
             "button": button, "buttons": 0, "clickCount": click_count},
        ):
            await self._input_dispatch(alias, "Input.dispatchMouseEvent", params)
        return True

    # Named keys need their real text and virtual key code. A bare keyDown with
    # only `key` never reaches the browser's default action, so pressing Enter
    # to submit a form silently does nothing.
    KEY_CODES = {
        "Enter": (13, "\r", "Enter"),
        "Tab": (9, "", "Tab"),
        "Escape": (27, "", "Escape"),
        "Backspace": (8, "", "Backspace"),
        "ArrowUp": (38, "", "ArrowUp"),
        "ArrowDown": (40, "", "ArrowDown"),
        "ArrowLeft": (37, "", "ArrowLeft"),
        "ArrowRight": (39, "", "ArrowRight"),
        "Space": (32, " ", "Space"),
        " ": (32, " ", "Space"),
    }

    async def key(self, key: str, alias: str | None = None):
        code, text, named = self.KEY_CODES.get(key, (0, key if len(key) == 1 else "", key))
        params: dict[str, Any] = {"key": key, "code": named, "windowsVirtualKeyCode": code}
        if text:
            params["text"] = text
            params["unmodifiedText"] = text
        await self._input_dispatch(alias, "Input.dispatchKeyEvent", {**params, "type": "keyDown"})
        await self._input_dispatch(alias, "Input.dispatchKeyEvent", {**params, "type": "keyUp"})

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
            ref = args["ref"]
            if not await self.js_for_ref(ref, f"(()=>{{const e={ref_expr(ref)};return !!e}})()"):
                raise RuntimeError(await self.explain_missing_ref(ref))
            expr = f"(()=>{{const e={ref_expr(ref)};if(!e)return '';return (e.innerText||e.value||e.textContent||'').trim();}})()"
            value = await self.js_for_ref(ref, expr) or ""
        else:
            value = await self.browser.js("(() => document.body ? document.body.innerText : '')()") or ""
        if len(value) > limit:
            return value[:limit] + f"\n…[truncated, {len(value)} chars total]"
        return value

    async def scroll(self, args: dict):
        if args.get("ref"):
            ref = args["ref"]
            if not await self.js_for_ref(ref, f"(()=>{{const e={ref_expr(ref)};return !!e}})()"):
                raise RuntimeError(await self.explain_missing_ref(ref))
            await self.js_for_ref(ref, f"(()=>{{const e={ref_expr(ref)};if(!e)return false;e.scrollIntoView({{block:'center'}});return true}})()")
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
        if not await self.js_for_ref(ref, f"(()=>{{const e={ref_expr(ref)};return !!e}})()"):
            raise RuntimeError(await self.explain_missing_ref(ref))
        result = await self.js_for_ref(ref,
            "(()=>{const e=" + ref_expr(ref) + ";"
            "if(!e)return {missing:true};"
            "if(e.tagName!=='SELECT')throw new Error('not a select: '+e.tagName);"
            "const want=" + json.dumps(values) + ";const picked=[];"
            "for(const o of e.options){if(want.includes(o.value)||want.includes((o.text||'').trim())){o.selected=true;picked.push(o.value);}}"
            "if(!picked.length)throw new Error('no option matched: '+JSON.stringify(want));"
            "e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));"
            "return {selected:Array.from(e.selectedOptions).map(o=>o.value)};})()"
        )
        if isinstance(result, dict) and result.get("missing"):
            raise RuntimeError(await self.explain_missing_ref(ref))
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

    async def _find_node_in_documents(self, root_id: int, local_ref: str):
        """Resolve a ref's nodeId, including elements inside same-origin frames.

        A same-origin iframe has its own Document node in the DOM tree, so a
        query scoped to the top document's root misses elements inside it.
        DOM.performSearch walks the whole tree instead, which is what makes
        uploads work for an input nested in a same-origin frame (a shadow-DOM
        input is found the same way).
        """
        selector = f'[data-abu-ref="{local_ref}"]'
        found = await self.browser.call("DOM.querySelector", {"nodeId": root_id, "selector": selector})
        node_id = found.get("nodeId")
        if node_id:
            return node_id
        search = await self.browser.call("DOM.performSearch", {"query": selector})
        search_id, count = search.get("searchId"), search.get("resultCount", 0)
        if not search_id or not count:
            return None
        try:
            matches = await self.browser.call("DOM.getSearchResults", {
                "searchId": search_id, "fromIndex": 0, "toIndex": count,
            })
            ids = matches.get("nodeIds") or []
            return ids[0] if ids else None
        finally:
            await self.browser.call("DOM.discardSearchResults", {"searchId": search_id})

    async def upload_file(self, args: dict):
        ref, paths = args["ref"], args["paths"]
        local_ref = split_ref(ref)[1]
        # Walk the main document and same-origin frames for the node id: a
        # display:none or in-iframe file input is not reachable any other way,
        # and DOM.getDocument(pierce) only crosses shadow roots.
        node = await self.browser.call("DOM.getDocument", {"depth": -1, "pierce": True})
        node_id = await self._find_node_in_documents(node["root"]["nodeId"], local_ref)
        if not node_id:
            raise RuntimeError(
                f"file input {ref} was not found in the top document or a same-origin "
                f"frame. browser_upload_file cannot target file inputs inside a "
                f"cross-origin iframe."
            )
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

    # Tools that operate on a tab's page state and therefore accept tabId.
    # Refs are deliberately excluded: a ref belongs to one snapshot of one
    # document, so letting a ref-based tool target a different tab would create
    # "click element from tab A in tab B" ambiguity that the single ref ledger
    # cannot detect.
    TAB_SCOPED_TOOLS = frozenset({
        "browser_navigate", "browser_press_key", "browser_scroll", "browser_wait_for",
        "browser_get_text", "browser_back", "browser_forward", "browser_reload",
        "browser_cookie", "browser_evaluate", "browser_take_screenshot", "browser_cdp",
        "browser_snapshot",
    })

    async def call_tool(self, name: str, args: dict):
        tab_id = args.get("tabId")
        tab_id = str(tab_id).strip() if tab_id else None
        # Read-only inspection must not touch the selected tab, so it is handled
        # before ready() (which selects and connects a target).
        if name == "browser_snapshot" and tab_id:
            return await self.snapshot_tab(tab_id)
        if name == "browser_tabs" and (args.get("action") or "list") == "list":
            ts = [t for t in await cdp_tabs() if t.get("type") == "page"]
            header = f"current: {self.target.get('id') if self.target else None}"
            lines = [
                f"{i}: {t.get('id')} {t.get('title')} {t.get('url')}" for i, t in enumerate(ts)
            ]
            return header + "\n" + "\n".join(lines)
        if tab_id and name in self.TAB_SCOPED_TOOLS:
            # A ref is only meaningful for the document it was snapshotted from, so
            # combining ref + tabId would be ambiguous. Reject it instead of
            # silently preferring one.
            if args.get("ref"):
                raise RuntimeError(
                    f"{name} accepts either tabId or ref, not both: a ref belongs to the "
                    f"document it was snapshotted from, so it cannot be applied to a "
                    f"different tab. Select the tab with browser_tabs, then call "
                    f"browser_snapshot and use the refs it returns."
                )
            return await self.act_on_tab(tab_id, lambda: self._dispatch(name, args))
        return await self._dispatch(name, args)

    async def _dispatch(self, name: str, args: dict):
        b = await self.ready()
        if name == "browser_navigate":
            url = args["url"]
            # Reject obviously malformed input with a message that names it,
            # instead of letting Page.navigate answer with a generic rejection.
            # Only reject strings that have no scheme and are not a bare host:
            # relative paths, about: and data: URLs must keep working.
            parsed = urlsplit(url)
            if not parsed.scheme and not url.startswith(("/", "./", "../")):
                raise RuntimeError(f"Cannot navigate to invalid URL: {url!r}")
            result = await b.call("Page.navigate", {"url": url})
            if result.get("errorText"):
                raise RuntimeError(f"Cannot navigate to {url!r}: {result['errorText']}")
            # Wait for the *new* document: Page.navigate is asynchronous and the
            # previous page keeps reporting complete for a moment.
            await self.wait_ready(expected_url=url)
            # The returned snapshot carries fresh refs for the new document, so tell
            # the caller explicitly that any previously held refs are dead.
            return await self.snapshot()
        if name == "browser_snapshot":
            # tabId was already handled by call_tool; reaching here means "use the
            # currently selected tab".
            return await self.snapshot()
        if name == "browser_click":
            ref = args["ref"]
            button = args.get("button") or "left"
            click_count = int(args.get("clickCount") or 1)
            try:
                await self.mouse_click(ref, button, click_count)
                detail = f"clicked {ref} (real mouse, {button}, clickCount={click_count})"
            except RuntimeError as e:
                # Fall back to a DOM click for elements with no layout box
                # (e.g. an element in a collapsed container). A stale ref cannot be
                # fixed by a retry, so surface the explanatory message instead.
                log.warning("real mouse click on %s failed (%s); trying DOM click", ref, e)
                ok = await self.js_for_ref(ref, f"(()=>{{let e={ref_expr(ref)};return !!e}})()")
                if not ok:
                    raise RuntimeError(await self.explain_missing_ref(ref)) from e
                await self.js_for_ref(ref, f"(()=>{{let e={ref_expr(ref)};e.click();return true}})()")
                detail = f"clicked {ref} (DOM fallback, clickCount={click_count})"
            return await self.maybe_snapshot(args, detail)
        if name == "browser_type":
            ref = args["ref"]
            if not await self.js_for_ref(ref, f"(()=>{{const e={ref_expr(ref)};return !!e}})()"):
                raise RuntimeError(await self.explain_missing_ref(ref))
            target_expr = ref_expr(ref)
            # Focus, clear and seed the value inside the element's own frame, then
            # insert real keystrokes so framework listeners observe the input.
            prepared = await self.js_for_ref(ref, f"(()=>{{const e={target_expr};if(!e)return false;"
                                                 "e.focus();"
                                                 "if('value' in e)e.value='';"
                                                 "e.dispatchEvent(new Event('input',{bubbles:true}));return true;})()")
            if not prepared:
                raise RuntimeError(await self.explain_missing_ref(ref))
            await self._input_dispatch(split_ref(ref)[0], "Input.insertText", {"text": args["text"]})
            if args.get("submit"):
                await self.key("Enter", alias=split_ref(ref)[0])
            return await self.maybe_snapshot(args, f"typed into {args['ref']}")
        if name == "browser_press_key":
            await self.key(args["key"])
            return await self.maybe_snapshot(args, f"pressed {args['key']}")
        if name == "browser_hover":
            box = await self.element_box(args["ref"])
            await self._input_dispatch(split_ref(args["ref"])[0], "Input.dispatchMouseEvent",
                                       {"type": "mouseMoved", "x": box["x"], "y": box["y"]})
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
                # Selecting by id is stable; the index shifts when tabs open or
                # close, so an id is preferred whenever the caller has one.
                want_id = args.get("tabId")
                if want_id:
                    chosen = next((t for t in ts if t.get("id") == str(want_id).strip()), None)
                    if chosen is None:
                        known = ", ".join(str(t.get("id")) for t in ts) or "none"
                        raise RuntimeError(f"no tab with id {want_id!r}. Open tabs: {known}")
                else:
                    index = args.get("index")
                    if index is None or not 0 <= int(index) < len(ts):
                        raise RuntimeError(f"tab index out of range: {index} (have {len(ts)} tabs)")
                    chosen = ts[int(index)]
                self.target = chosen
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
            return "\n".join(
                f"{i}: {t.get('id')} {t.get('title')} {t.get('url')}"
                for i, t in enumerate(ts)
            )
        if name == "browser_evaluate":
            fn = args["function"]
            if args.get("ref"):
                # Pass null instead of a throwing lookup so a removed element is
                # reported by explain_missing_ref, not as a bare page error.
                expression = f"(async()=>{{let f=({fn});const el={ref_expr(args['ref'])};return typeof f==='function'?await f(el||undefined):f}})()"
                value = await self.js_for_ref(args["ref"], expression)
            else:
                expression = f"(async()=>{{let f=({fn});return typeof f==='function'?await f(undefined):f}})()"
                value = await b.js(expression)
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
