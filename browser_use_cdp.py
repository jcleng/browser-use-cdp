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
            if msg.get("id") == ident:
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

async def json_url(path: str):
    url = f"http://{CDP_HOST}:{CDP_PORT}{path}"
    log.info("CDP HTTP GET start url=%s host=%s port=%s path=%s", url, CDP_HOST, CDP_PORT, path)
    def read():
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                data = json.load(response)
                log.info("CDP HTTP GET success url=%s status=%s content_type=%s", url, response.status, response.headers.get("Content-Type"))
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

SNAPSHOT_JS = r'''(() => {
  let n=0, out=[]; const seen=new WeakSet();
  function walk(e, depth=0) {
    if (!e || seen.has(e) || depth>12) return; seen.add(e);
    const role=e.getAttribute?.('role') || ({A:'link',BUTTON:'button',INPUT:'textbox',TEXTAREA:'textbox',SELECT:'combobox'}[e.tagName]||'');
    const name=(e.getAttribute?.('aria-label')||e.innerText||e.value||e.getAttribute?.('placeholder')||'').trim().replace(/\s+/g,' ').slice(0,160);
    if(role && name) { const ref='e'+(++n); e.setAttribute('data-abu-ref',ref); out.push({ref,role,name}); }
    for(const c of e.children||[]) walk(c,depth+1);
  }
  walk(document.body); return out;
})()'''

TOOLS = [
 {"name":"browser_navigate","description":"Navigate the current tab.","inputSchema":{"type":"object","properties":{"url":{"type":"string"}},"required":["url"]}},
 {"name":"browser_snapshot","description":"Return actionable page elements with refs.","inputSchema":{"type":"object","properties":{}}},
 {"name":"browser_click","description":"Click an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"}},"required":["ref"]}},
 {"name":"browser_type","description":"Replace and type into an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"text":{"type":"string"},"submit":{"type":"boolean"}},"required":["ref","text"]}},
 {"name":"browser_press_key","description":"Press a key through CDP.","inputSchema":{"type":"object","properties":{"key":{"type":"string"}},"required":["key"]}},
 {"name":"browser_tabs","description":"List or select tabs.","inputSchema":{"type":"object","properties":{"action":{"type":"string","enum":["list","select"]},"index":{"type":"integer"}}}},
 {"name":"browser_evaluate","description":"Evaluate JavaScript in the page.","inputSchema":{"type":"object","properties":{"function":{"type":"string"},"ref":{"type":"string"}},"required":["function"]}},
 {"name":"browser_take_screenshot","description":"Take a screenshot.","inputSchema":{"type":"object","properties":{}}},
 {"name":"browser_new_tab","description":"Open a page and switch the session to it. With newWindow false (default) the page opens as a tab in the current window; with newWindow true it opens in a new window. Falls back to window.open when the browser refuses Target.createTarget with newWindow:false.","inputSchema":{"type":"object","properties":{"url":{"type":"string","description":"URL to open, defaults to about:blank"},"newWindow":{"type":"boolean","description":"Open in a new window (true) or a tab in the current window (false)","default":False},"background":{"type":"boolean","description":"Do not focus the new target","default":False},"width":{"type":"integer","description":"Window width when newWindow is true"},"height":{"type":"integer","description":"Window height when newWindow is true"}},"required":[]}},
 {"name":"browser_cdp","description":"Send a raw Chrome DevTools Protocol command to the currently selected page target. Use this when the other browser tools do not expose the CDP capability you need. The method is a CDP method such as Runtime.evaluate, Emulation.setDeviceMetricsOverride, Network.setExtraHTTPHeaders, DOM.getDocument, or Page.printToPDF. Params must be the native CDP parameter object. This tool only sends commands to the selected page target and does not start a browser.","inputSchema":{"type":"object","properties":{"method":{"type":"string","description":"Native CDP method, for example Runtime.evaluate"},"params":{"type":"object","description":"Native CDP method parameters"}},"required":["method"]}},
]

class BrowserSession:
    def __init__(self):
        self.browser: CDP | None = None
        self.target: dict | None = None

    async def ready(self):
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
        return json.dumps(await self.browser.js(SNAPSHOT_JS), ensure_ascii=False, indent=2)

    async def key(self, key: str):
        await self.browser.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key})
        await self.browser.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key})

    async def call_tool(self, name: str, args: dict):
        b = await self.ready()
        if name == "browser_navigate":
            await b.call("Page.navigate", {"url": args["url"]})
            await asyncio.sleep(.25)
            return await self.snapshot()
        if name == "browser_snapshot":
            return await self.snapshot()
        if name == "browser_click":
            ref = ref_expr(args["ref"])
            return await b.js(f"(()=>{{let e={ref};if(!e)throw new Error('ref not found: '+{json.dumps(args['ref'])});e.click();return true}})()")
        if name == "browser_type":
            ref = ref_expr(args["ref"])
            await b.js(f"(()=>{{let e={ref};if(!e)throw new Error('ref not found: '+{json.dumps(args['ref'])});e.focus();if('value' in e)e.value='';e.dispatchEvent(new Event('input',{{bubbles:true}}));return true}})()")
            await b.call("Input.insertText", {"text": args["text"]})
            if args.get("submit"):
                await self.key("Enter")
            return await self.snapshot()
        if name == "browser_press_key":
            await self.key(args["key"])
            return await self.snapshot()
        if name == "browser_tabs":
            ts = [t for t in await cdp_tabs() if t.get("type") == "page"]
            if args.get("action", "list") == "select":
                self.target = ts[args["index"]]
                if self.browser:
                    await self.browser.close()
                self.browser = None
                await self.ready()
            return "\n".join(f"{i}: {t.get('title')} {t.get('url')}" for i, t in enumerate(ts))
        if name == "browser_evaluate":
            fn, arg = args["function"], (ref_expr(args["ref"]) if args.get("ref") else "undefined")
            value = await b.js(f"(async()=>{{let f=({fn});return typeof f==='function'?await f({arg}):f}})()")
            return json.dumps(value, ensure_ascii=False)
        if name == "browser_take_screenshot":
            data = (await b.call("Page.captureScreenshot", {"format": "png"}))["data"]
            return {"type": "image", "data": data, "mimeType": "image/png"}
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
