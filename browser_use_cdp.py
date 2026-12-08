#!/usr/bin/env python3
"""MCP Streamable HTTP server for an already-running Chrome CDP browser.

This program never starts Chrome. Configure the existing browser with CDP_HOST/CDP_PORT.
"""
from __future__ import annotations
import asyncio, json, os, sys, urllib.request, uuid
from typing import Any
import websockets
from aiohttp import web

CDP_HOST = os.getenv("CDP_HOST", "127.0.0.1")
CDP_PORT = int(os.getenv("CDP_PORT", "9222"))
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8765"))
PROTOCOL = "2024-11-05"

class CDP:
    def __init__(self, ws_url: str):
        self.ws_url, self.ws, self.seq = ws_url, None, 0

    async def connect(self):
        self.ws = await websockets.connect(self.ws_url, max_size=32 * 1024 * 1024)

    async def call(self, method: str, params: dict | None = None):
        self.seq += 1
        ident = self.seq
        await self.ws.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await self.ws.recv())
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
    def read():
        with urllib.request.urlopen(url, timeout=3) as response:
            return json.load(response)
    return await asyncio.to_thread(read)

async def cdp_version() -> str:
    return (await json_url("/json/version"))["webSocketDebuggerUrl"]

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
]

class BrowserSession:
    def __init__(self):
        self.browser: CDP | None = None
        self.target: dict | None = None

    async def ready(self):
        pages = [t for t in await cdp_tabs() if t.get("type") == "page"]
        if not pages:
            raise RuntimeError("No page target found at the CDP endpoint")
        selected = self.target if self.target in pages else pages[0]
        if not self.browser or self.browser.ws_url != selected.get("webSocketDebuggerUrl"):
            self.target = selected
            self.browser = CDP(selected["webSocketDebuggerUrl"])
            await self.browser.connect()
            await self.browser.call("Runtime.enable")
            await self.browser.call("Page.enable")
        return self.browser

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
                    await self.browser.ws.close()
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
    if request.method == "DELETE":
        sid = request.headers.get("Mcp-Session-Id")
        if sid: mcp.sessions.pop(sid, None)
        return web.Response(status=200)
    if request.method != "POST":
        return web.Response(status=405, headers={"Allow": "POST, DELETE"}, text="MCP uses POST")
    try:
        body = await request.json()
        if isinstance(body, list):
            return web.json_response([await one_rpc(x, request) for x in body])
        response = await one_rpc(body, request)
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
        return web.json_response({"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":str(e)}}, status=400)

async def one_rpc(body: dict, request: web.Request):
    sid = request.headers.get("Mcp-Session-Id")
    session = mcp.sessions.get(sid) if sid else None
    try: return None if body.get("id") is None else rpc_response(body, await mcp.dispatch(body, session))
    except Exception as e: return rpc_response(body, error={"code":-32000,"message":str(e)})

async def main():
    print(f"CDP target: {CDP_HOST}:{CDP_PORT}; MCP Streamable HTTP: http://{MCP_HOST}:{MCP_PORT}/mcp", file=sys.stderr)
    app = web.Application()
    app.router.add_route("*", "/mcp", http_mcp)
    app.router.add_get("/health", lambda _: web.json_response({"ok": True, "cdp": f"{CDP_HOST}:{CDP_PORT}"}))
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, MCP_HOST, MCP_PORT).start()
    await asyncio.Event().wait()

if __name__ == "__main__": asyncio.run(main())
