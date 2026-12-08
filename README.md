# browser-use-cdp

Python MCP server that connects to an already-running Chrome through the Chrome DevTools Protocol (CDP). It does **not** download, start, or manage a browser binary.

## Start Chrome with CDP

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/browser-use-cdp-profile
# or Chromium / Chrome for Testing
```

The CDP address is configured by environment variables:

```bash
export CDP_HOST=127.0.0.1
export CDP_PORT=9222
export MCP_HOST=127.0.0.1
export MCP_PORT=8765
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python browser_use_cdp.py
```

The MCP transport is Streamable HTTP at `http://127.0.0.1:8765/mcp` (POST/DELETE with `Mcp-Session-Id`). The tool names follow `agent-browser-use`: `browser_snapshot` returns refs such as `e1`, and actions use those refs.

## Current tools

- `browser_navigate`
- `browser_snapshot`
- `browser_click`
- `browser_type`
- `browser_press_key`
- `browser_tabs`
- `browser_evaluate`
- `browser_take_screenshot`

This is the initial CDP core. More tools can be added without changing the browser integration: scroll, hover, drag, cookies, storage, network and downloads should all be implemented with CDP domains.

## Security

Keep both CDP and MCP bound to `127.0.0.1`. Do not expose port `9222` publicly: CDP grants full control over the browser, including cookies and page JavaScript.
