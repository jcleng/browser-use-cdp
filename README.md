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

- `browser_navigate`, `browser_back`, `browser_forward`, `browser_reload`, `browser_new_tab`
- `browser_snapshot` (refs such as `e1`; cross-origin frame refs such as `f1e3`)
- `browser_click`, `browser_hover`, `browser_type`, `browser_press_key`, `browser_select_option`
- `browser_scroll`, `browser_wait_for`, `browser_get_text`, `browser_tabs`
- `browser_cookie`, `browser_upload_file`, `browser_evaluate`, `browser_take_screenshot`
- `browser_cdp` (raw CDP escape hatch for methods with no dedicated tool)

## Benchmark: what works and what does not

`bench/` contains an end-to-end benchmark that drives the MCP server exactly like
a client would and reports a support matrix. It runs against local fixture pages
(no internet), opens its own scratch tab, and never touches tabs it did not open.

```bash
# against a running server (default http://127.0.0.1:8765/mcp)
python3 bench/run.py

# a subset, a machine-readable run, or a saved markdown report
python3 bench/run.py --filter pointer frames
python3 bench/run.py --json
python3 bench/run.py --output bench/report.md

# inventory only
python3 bench/run.py --list-tools
```

Exit code is `0` when nothing regressed, `1` when an expected-to-work case
failed, and `2` when the server is unreachable or the suite is defined
inconsistently. Verdicts:

| verdict | meaning |
|---|---|
| `pass` | works as documented |
| `contract` | refused with the documented error (expected, not a failure) |
| `fail` | expected to work and did not — regression |
| `xfail` | a known failure on the target Chrome, tracked |
| `unsupported` | no tool exposes the capability (feature gap) |
| `skip` | not applicable on this browser/build |

Capability gaps (drag-and-drop, storage, downloads, network/console capture,
dialog handling, window control, bulk form fill) are listed in
`bench/unsupported.py`, and `bench/report.md` is the generated report.

The benchmark also covers areas the code used to get wrong, now fixed and
regression-guarded: cross-origin iframe clicks and typing (Input events are sent
to the frame's own CDP session), same-origin iframe click coordinates, stale-ref
detection after navigation, elements inside `display:none` containers being
listed with `hidden: true`, and CDP exceptions surfacing their real message
instead of the literal `Uncaught`.

## Security

Keep both CDP and MCP bound to `127.0.0.1`. Do not expose port `9222` publicly: CDP grants full control over the browser, including cookies and page JavaScript.
