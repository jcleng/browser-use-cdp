#!/usr/bin/env python3
"""Small MCP server for an already running Chrome DevTools Protocol browser.

The browser is never started by this program. Set CDP_HOST and CDP_PORT, then
start Chrome yourself with --remote-debugging-port=9222.
"""
from __future__ import annotations
import asyncio, base64, json, os, re, sys, urllib.request, uuid
from typing import Any
import websockets

HOST = os.getenv("CDP_HOST", "127.0.0.1")
PORT = int(os.getenv("CDP_PORT", "9222"))
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8765"))

class CDP:
    def __init__(self, ws: str):
        self.ws_url, self.ws, self.seq = ws, None, 0
    async def connect(self): self.ws = await websockets.connect(self.ws_url, max_size=32*1024*1024)
    async def call(self, method: str, params: dict | None = None):
        self.seq += 1; ident = self.seq
        await self.ws.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == ident:
                if "error" in msg: raise RuntimeError(msg["error"].get("message", str(msg["error"])))
                return msg.get("result", {})
    async def js(self, expression: str):
        r = await self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r: raise RuntimeError(r["exceptionDetails"].get("text", "JavaScript evaluation failed"))
        return r.get("result", {}).get("value")

async def endpoint() -> str:
    with urllib.request.urlopen(f"http://{HOST}:{PORT}/json/version", timeout=3) as r:
        return json.load(r)["webSocketDebuggerUrl"]

async def tabs():
    with urllib.request.urlopen(f"http://{HOST}:{PORT}/json/list", timeout=3) as r: return json.load(r)

def ref_expr(ref: str) -> str:
    # Refs are generated in the page itself and are resolved through a DOM attribute.
    return f"document.querySelector('[data-abu-ref={json.dumps(ref)}]')"

SNAPSHOT_JS = r'''(() => {
 let n=0, out=[]; const seen=new WeakSet();
 function walk(e, depth=0) { if (!e || seen.has(e) || depth>12) return; seen.add(e);
  const r=e.getAttribute?.('role') || ({A:'link',BUTTON:'button',INPUT:'textbox',TEXTAREA:'textbox',SELECT:'combobox'}[e.tagName]||'');
  const name=(e.getAttribute?.('aria-label')||e.innerText||e.value||e.getAttribute?.('placeholder')||'').trim().replace(/\s+/g,' ').slice(0,160);
  if(r && name) { const ref='e'+(++n); e.setAttribute('data-abu-ref',ref); out.push({ref,role:r,name}); }
  for(const c of e.children||[]) walk(c,depth+1);
 } walk(document.body); return out; })()'''

TOOLS = [
 {"name":"browser_navigate","description":"Navigate the current tab.","inputSchema":{"type":"object","properties":{"url":{"type":"string"}},"required":["url"]}},
 {"name":"browser_snapshot","description":"Return actionable page elements with refs.","inputSchema":{"type":"object"}},
 {"name":"browser_click","description":"Click an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"}},"required":["ref"]}},
 {"name":"browser_type","description":"Replace and type into an element by ref.","inputSchema":{"type":"object","properties":{"ref":{"type":"string"},"text":{"type":"string"},"submit":{"type":"boolean"}},"required":["ref","text"]}},
 {"name":"browser_press_key","description":"Press a key using CDP Input.dispatchKeyEvent.","inputSchema":{"type":"object","properties":{"key":{"type":"string"}},"required":["key"]}},
 {"name":"browser_tabs","description":"List or select tabs.","inputSchema":{"type":"object","properties":{"action":{"type":"string","enum":["list","select"]},"index":{"type":"integer"}}}},
 {"name":"browser_evaluate","description":"Evaluate JavaScript in the page.","inputSchema":{"type":"object","properties":{"function":{"type":"string"},"ref":{"type":"string"}},"required":["function"]}},
 {"name":"browser_take_screenshot","description":"Take a screenshot.","inputSchema":{"type":"object"}},
]

class Server:
 def __init__(self): self.browser: CDP|None=None; self.target=None
 async def ready(self):
  ts=await tabs(); pages=[t for t in ts if t.get('type')=='page']
  if not pages: raise RuntimeError('No page target found at CDP endpoint')
  self.target=pages[0]
  if not self.browser or self.browser.ws_url != self.target.get('webSocketDebuggerUrl'):
   self.browser=CDP(self.target['webSocketDebuggerUrl']); await self.browser.connect(); await self.browser.call('Runtime.enable'); await self.browser.call('Page.enable')
  return self.browser
 async def call(self,name,a):
  b=await self.ready()
  if name=='browser_navigate': await b.call('Page.navigate',{'url':a['url']}); await asyncio.sleep(.25); return await self.snapshot()
  if name=='browser_snapshot': return await self.snapshot()
  if name=='browser_click': await b.js(f"(()=>{{let e={ref_expr(a['ref'])}; if(!e) throw new Error('ref not found: '+{json.dumps(a['ref'])}); e.click(); return true}})()") ; return await self.snapshot()
  if name=='browser_type':
   ref=ref_expr(a['ref']); await b.js(f"(()=>{{let e={ref}; if(!e) throw new Error('ref not found: '+{json.dumps(a['ref'])}); e.focus(); if('value' in e) e.value=''; e.dispatchEvent(new Event('input',{{bubbles:true}}));return true}})()")
   for ch in a['text']: await b.call('Input.insertText',{'text':ch})
   if a.get('submit'): await self.key('Enter')
   return await self.snapshot()
  if name=='browser_press_key': await self.key(a['key']); return await self.snapshot()
  if name=='browser_tabs':
   ts=await tabs()
   if a.get('action','list')=='select':
    target=ts[a['index']]; self.target=target; self.browser=None; await self.ready()
   return '\n'.join(f"{i}: {t.get('title')} {t.get('url')}" for i,t in enumerate(ts) if t.get('type')=='page')
  if name=='browser_evaluate':
   fn=a['function']; arg=ref_expr(a['ref']) if a.get('ref') else 'undefined'; return json.dumps(await b.js(f"(async()=>{{let f=({fn});return typeof f==='function'?await f({arg}):f}})()"),ensure_ascii=False)
  if name=='browser_take_screenshot':
   d=(await b.call('Page.captureScreenshot',{'format':'png'}))['data']; return {"image":d,"mimeType":"image/png"}
  raise RuntimeError('unknown tool '+name)
 async def snapshot(self): return json.dumps(await self.browser.js(SNAPSHOT_JS),ensure_ascii=False,indent=2)
 async def key(self,k): await self.browser.call('Input.dispatchKeyEvent',{'type':'keyDown','key':k}); await self.browser.call('Input.dispatchKeyEvent',{'type':'keyUp','key':k})

async def handler(ws):
 s=Server()
 async for raw in ws:
  req=json.loads(raw); mid=req.get('id'); method=req.get('method'); result=None; error=None
  try:
   if method=='initialize': result={'protocolVersion':'2024-11-05','capabilities':{'tools':{'listChanged':False}},'serverInfo':{'name':'browser-use-cdp','version':'0.1.0'}}
   elif method=='ping': result={}
   elif method=='tools/list': result={'tools':TOOLS}
   elif method=='tools/call': result={'content':[{'type':'text','text':str(await s.call(req['params']['name'],req['params'].get('arguments',{})))}]}
   else: error={'code':-32601,'message':'method not found'}
  except Exception as e: error={'code':-32000,'message':str(e)}
  if mid is not None: await ws.send(json.dumps({'jsonrpc':'2.0','id':mid,**({'result':result} if error is None else {'error':error})}))

async def main():
 print(f'CDP target: {HOST}:{PORT}; MCP WebSocket: {MCP_HOST}:{MCP_PORT}',file=sys.stderr)
 async with websockets.serve(handler,MCP_HOST,MCP_PORT): await asyncio.Future()
if __name__=='__main__': asyncio.run(main())
