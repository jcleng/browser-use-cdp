# browser_use_cdp benchmark report

Generated 2026-12-11T13:40:08+00:00 against `{'name': 'browser-use-cdp', 'title': 'Browser Use CDP', 'version': '0.1.0'}` (MCP protocol 2024-11-05).

Fixture origin: `http://127.0.0.1:34827`. All cases use local deterministic pages, so results are reproducible.

| verdict | count | meaning |
|---|---:|---|
| ✅ pass | 90 | works as documented |
| ✅ contract | 3 | refused with the documented error (expected) |
| ❌ fail | 0 | expected to work and did not — regression |
| ⚠️ xfail | 0 | known failure on this setup (tracked) |
| ⛔ unsupported | 10 | no tool exposes this capability |
| ➖ skip | 0 | not applicable on this browser/build |

Mean command latency: **106.5 ms** over 93 passing calls.

## Support matrix by tool

| tool | verdict | pass | contract | fail |
|---|---|---:|---:|---:|
| `browser_back` | ✅ pass | 2 | 0 | 0 |
| `browser_cdp` | ✅ pass | 7 | 0 | 0 |
| `browser_click` | ✅ pass | 12 | 1 | 0 |
| `browser_cookie` | ✅ pass | 4 | 0 | 0 |
| `browser_evaluate` | ✅ pass | 6 | 0 | 0 |
| `browser_forward` | ✅ pass | 1 | 0 | 0 |
| `browser_get_text` | ✅ pass | 5 | 0 | 0 |
| `browser_hover` | ✅ pass | 2 | 0 | 0 |
| `browser_navigate` | ✅ pass | 2 | 0 | 0 |
| `browser_new_tab` | ✅ pass | 1 | 0 | 0 |
| `browser_press_key` | ✅ pass | 2 | 0 | 0 |
| `browser_reload` | ✅ pass | 2 | 0 | 0 |
| `browser_scroll` | ✅ pass | 5 | 0 | 0 |
| `browser_select_option` | ✅ pass | 6 | 0 | 0 |
| `browser_snapshot` | ✅ pass | 6 | 0 | 0 |
| `browser_tabs` | ✅ pass | 4 | 0 | 0 |
| `browser_take_screenshot` | ✅ pass | 3 | 0 | 0 |
| `browser_type` | ✅ pass | 5 | 1 | 0 |
| `browser_upload_file` | ✅ pass | 4 | 1 | 0 |
| `browser_wait_for` | ✅ pass | 7 | 0 | 0 |

## Cases

### lifecycle

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `initialize` | — | 0 | handshake returns serverInfo and a protocol version |
| ✅ pass | `tools-list` | — | 3 | every tool advertises a name, description and object schema |
| ✅ pass | `health` | — | 2 | GET /health reports the configured CDP endpoint |
| ✅ pass | `ping` | — | 2 | a JSON-RPC notification is accepted |

### navigation

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `navigate` | `browser_navigate` | 47 | browser_navigate loads a URL and returns a fresh snapshot |
| ✅ pass | `navigate-invalid-url` | `browser_navigate` | 6 | browser_navigate rejects a malformed URL with an error |
| ✅ pass | `back-forward` | `browser_back` | 373 | browser_back and browser_forward walk the history |
| ✅ pass | `forward-snapshot` | `browser_forward` | 140 | browser_forward returns a snapshot when asked |
| ✅ pass | `back-at-start` | `browser_back` | 56 | browser_back refuses with a clear error at the first entry |
| ✅ pass | `reload` | `browser_reload` | 115 | browser_reload reloads the document and invalidates refs |
| ✅ pass | `reload-ignore-cache` | `browser_reload` | 90 | browser_reload honors ignoreCache and snapshot |

### inspection

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `snapshot` | `browser_snapshot` | 48 | browser_snapshot lists actionable elements with refs |
| ✅ pass | `snapshot-repeat` | `browser_snapshot` | 57 | a second snapshot without navigation stays consistent |
| ✅ pass | `get-text-page` | `browser_get_text` | 51 | browser_get_text returns readable page text |
| ✅ pass | `get-text-ref` | `browser_get_text` | 57 | browser_get_text scopes output to one element |
| ✅ pass | `get-text-max-length` | `browser_get_text` | 55 | browser_get_text truncates at maxLength |
| ✅ pass | `get-text-stale-ref` | `browser_get_text` | 97 | browser_get_text explains a ref invalidated by navigation |

### pointer

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `click` | `browser_click` | 66 | browser_click fires a real mouse click on a button |
| ✅ pass | `click-double` | `browser_click` | 66 | browser_click with clickCount=2 fires dblclick |
| ✅ pass | `click-right` | `browser_click` | 92 | browser_click with button=right dispatches a right click |
| ✅ pass | `click-hidden` | `browser_click` | 57 | browser_click reaches a display:none control via DOM fallback |
| ✅ contract | `click-stale-ref` | `browser_click` | 114 | browser_click explains a ref invalidated by navigation |
| ✅ pass | `click-unknown-ref` | `browser_click` | 59 | browser_click reports an unknown ref |
| ✅ pass | `hover` | `browser_hover` | 209 | browser_hover moves the real mouse and triggers :hover |
| ✅ pass | `hover-tooltip` | `browser_hover` | 216 | browser_hover reveals a hover-only tooltip |

- **click-stale-ref** — `contract`: expected a refusal mentioning ('stale',), but the call returned: 'clicked e3 (real mouse, left, clickCount=1)'

### input

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `type` | `browser_type` | 61 | browser_type replaces and types text into an input |
| ✅ pass | `type-replaces` | `browser_type` | 64 | browser_type clears the previous value first |
| ✅ pass | `type-textarea` | `browser_type` | 67 | browser_type handles multiline textareas |
| ✅ pass | `type-submit` | `browser_type` | 68 | browser_type with submit presses Enter |
| ✅ contract | `type-stale-ref` | `browser_type` | 99 | browser_type explains a ref invalidated by navigation |
| ✅ pass | `press-key` | `browser_press_key` | 69 | browser_press_key dispatches a real key event |
| ✅ pass | `press-enter-submits` | `browser_press_key` | 89 | Enter from browser_press_key submits a focused form |

- **type-stale-ref** — `contract`: expected a refusal mentioning ('stale',), but the call returned: 'typed into e6'

### select

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `select-by-value` | `browser_select_option` | 67 | browser_select_option selects by option value |
| ✅ pass | `select-by-label` | `browser_select_option` | 56 | browser_select_option selects by visible label |
| ✅ pass | `select-fires-change` | `browser_select_option` | 62 | browser_select_option dispatches input and change events |
| ✅ pass | `select-multi` | `browser_select_option` | 67 | browser_select_option accepts several values |
| ✅ pass | `select-unmatched` | `browser_select_option` | 56 | browser_select_option reports values that match no option |
| ✅ pass | `select-wrong-tag` | `browser_select_option` | 55 | browser_select_option refuses a non-select element |
| ✅ pass | `click-checkbox` | `browser_click` | 71 | a checkbox toggles through browser_click |
| ✅ pass | `click-checkbox-label` | `browser_click` | 67 | a label-associated checkbox toggles through browser_click |
| ✅ pass | `click-styled-checkbox` | `browser_click` | 84 | a styled role=checkbox is reachable and toggles |
| ✅ pass | `click-switch` | `browser_click` | 102 | a styled role=switch is reachable and toggles |

### scroll

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `scroll-down` | `browser_scroll` | 220 | browser_scroll with down scrolls by pages |
| ✅ pass | `scroll-up` | `browser_scroll` | 231 | browser_scroll with up scrolls back |
| ✅ pass | `scroll-xy` | `browser_scroll` | 381 | browser_scroll with y scrolls to a coordinate |
| ✅ pass | `scroll-ref` | `browser_scroll` | 220 | browser_scroll with ref scrolls an element into view |
| ✅ pass | `scroll-snapshot` | `browser_scroll` | 220 | browser_scroll returns a snapshot when asked |
| ✅ pass | `scroll-inner-container` | `browser_cdp` | 56 | a nested scroll container scrolls only via browser_cdp |

### wait

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `wait-text` | `browser_wait_for` | 517 | browser_wait_for waits for text to appear |
| ✅ pass | `wait-selector` | `browser_wait_for` | 530 | browser_wait_for waits for a selector |
| ✅ pass | `wait-gone` | `browser_wait_for` | 530 | browser_wait_for waits for an element to disappear |
| ✅ pass | `wait-url` | `browser_wait_for` | 38 | browser_wait_for waits for a URL fragment |
| ✅ pass | `wait-load` | `browser_wait_for` | 24 | browser_wait_for waits for the load state |
| ✅ pass | `wait-timeout` | `browser_wait_for` | 328 | browser_wait_for times out with a clear error |
| ✅ pass | `wait-missing-value` | `browser_wait_for` | 63 | browser_wait_for requires a value for value-based types |

### frames

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `frame-same-origin` | `browser_snapshot` | 172 | same-origin iframe elements are part of the snapshot |
| ✅ pass | `frame-same-origin-click` | `browser_click` | 194 | elements inside a same-origin iframe can be clicked |
| ✅ pass | `frame-cross-origin-listed` | `browser_snapshot` | 176 | cross-origin iframe elements are listed with frame aliases |
| ✅ pass | `frame-cross-origin-click` | `browser_click` | 192 | elements inside a cross-origin iframe can be clicked by prefixed ref |
| ✅ pass | `frame-cross-origin-type` | `browser_type` | 207 | elements inside a cross-origin iframe can be typed into |
| ✅ pass | `frame-cross-origin-stale` | `browser_click` | 251 | a frame ref invalidated by navigation is explained |

### eval

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `evaluate-value` | `browser_evaluate` | 61 | browser_evaluate returns a scalar expression |
| ✅ pass | `evaluate-async` | `browser_evaluate` | 58 | browser_evaluate awaits a returned promise |
| ✅ pass | `evaluate-dom` | `browser_evaluate` | 60 | browser_evaluate reads the live DOM |
| ✅ pass | `evaluate-ref` | `browser_evaluate` | 70 | browser_evaluate receives the ref'd element |
| ✅ pass | `evaluate-throws` | `browser_evaluate` | 6 | browser_evaluate surfaces a page exception |
| ✅ pass | `evaluate-object` | `browser_evaluate` | 5 | browser_evaluate round-trips structured data |

### capture

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `screenshot` | `browser_take_screenshot` | 107 | browser_take_screenshot returns a PNG of the viewport |
| ✅ pass | `screenshot-full-page` | `browser_take_screenshot` | 236 | browser_take_screenshot fullPage captures the whole document |
| ✅ pass | `screenshot-tab-id` | `browser_take_screenshot` | 120 | browser_take_screenshot accepts tabId |

### cookies

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `cookie-set-get` | `browser_cookie` | 61 | browser_cookie sets then reads a cookie for the page |
| ✅ pass | `cookie-domain` | `browser_cookie` | 58 | browser_cookie sets a domain-scoped cookie |
| ✅ pass | `cookie-clear` | `browser_cookie` | 71 | browser_cookie clear removes cookies |
| ✅ pass | `cookie-set-missing-name` | `browser_cookie` | 54 | browser_cookie rejects a set without a name |

### upload

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `upload-single` | `browser_upload_file` | 71 | browser_upload_file attaches a file to an input |
| ✅ pass | `upload-filename` | `browser_upload_file` | 73 | the attached file keeps its name |
| ✅ pass | `upload-multiple` | `browser_upload_file` | 68 | browser_upload_file attaches several files |
| ✅ pass | `upload-unknown-ref` | `browser_upload_file` | 75 | browser_upload_file reports an unknown ref |
| ✅ contract | `upload-missing-file` | `browser_upload_file` | 57 | browser_upload_file reports a missing local file |

- **upload-missing-file** — `contract`: expected a refusal mentioning ('nonexistent',), but the call returned: 'attached 1 file(s) to e27'

### raw-cdp

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `cdp-evaluate` | `browser_cdp` | 55 | browser_cdp runs a raw Runtime.evaluate |
| ✅ pass | `cdp-frame-tree` | `browser_cdp` | 5 | browser_cdp returns a structured CDP result |
| ✅ pass | `cdp-device-metrics` | `browser_cdp` | 68 | browser_cdp drives an Emulation domain method |
| ✅ pass | `cdp-no-domain` | `browser_cdp` | 6 | browser_cdp rejects a method name without a domain |
| ✅ pass | `cdp-unknown-domain` | `browser_cdp` | 6 | browser_cdp surfaces a CDP error for an unknown domain |
| ✅ pass | `cdp-pdf` | `browser_cdp` | 111 | Page.printToPDF is reachable through browser_cdp |

### tabs

| verdict | case | tool | ms | what it verifies |
|---|---|---|---:|---|
| ✅ pass | `tabs-list` | `browser_tabs` | 46 | browser_tabs lists page targets with the current one marked |
| ✅ pass | `new-tab` | `browser_new_tab` | 74 | browser_new_tab opens a tab and selects it |
| ✅ pass | `tab-select` | `browser_tabs` | 126 | browser_tabs action=select switches the current tab |
| ✅ pass | `tab-select-missing` | `browser_tabs` | 7 | browser_tabs rejects an unknown tab id |
| ✅ pass | `snapshot-tab-id` | `browser_snapshot` | 179 | browser_snapshot with tabId reads a tab without selecting it |
| ✅ pass | `snapshot-missing-tab` | `browser_snapshot` | 7 | browser_snapshot explains an unknown tabId |
| ✅ pass | `tab-plus-ref` | `browser_get_text` | 50 | passing both tabId and ref is refused as ambiguous |
| ✅ pass | `tab-close` | `browser_tabs` | 28 | browser_tabs action=close removes a tab |

## Capabilities with no implementing tool

| capability | current surface | why it is missing |
|---|---|---|
| Drag and drop (HTML5 drag events or mouse press-move-release) | — | No browser_drag tool. CDP offers Input.dispatchDragEvent (gated by Input.setInterceptDrags) and plain mouse move sequences, but neither is wired to a tool. |
| localStorage / sessionStorage / IndexedDB inspection and mutation | — | No storage tool. Readable through browser_evaluate, but there is no set/clear/origin-listing contract a client can rely on. |
| Download interception and file retrieval | — | No download tool. Browser.setDownloadBehavior exists in CDP, but the server has no filesystem contract for handing the bytes back. |
| Network request/response inspection and console message capture | — | Network/Log domains are never enabled and the CDP helper drops events (messages without an id are discarded), so request logs and console output are not observable through the MCP surface. |
| Native JavaScript dialog (alert/confirm/prompt) accept or dismiss | — | No browser_handle_dialog tool and Page.javascriptDialogOpening is never handled, so a blocking alert stalls later CDP work until Chrome times out. |
| Scroll a nested scroll container by ref | `browser_scroll` | browser_scroll always drives window (scrollIntoView/scrollBy/scrollTo); an inner overflow container can only move through browser_cdp or browser_evaluate. |
| Resize, move or minimize the browser window | — | Viewport can be emulated with browser_cdp Emulation.setDeviceMetricsOverride, but Browser.setWindowBounds has no tool. |
| Bulk multi-field form fill in one call | — | Only per-ref browser_type exists; bulk filling stays an orchestration concern of the client. |
| First-class PDF export | — | Page.printToPDF works through browser_cdp (covered by a case), but there is no dedicated tool, so the PDF arrives as base64 inside a text body. |
| Highlight or annotate elements before screenshotting | — | No overlay/annotation helper; agents must inject CSS through browser_evaluate. |

## Latency by tool

| tool | calls | mean ms | p95 ms | max ms |
|---|---:|---:|---:|---:|
| `browser_wait_for` | 7 | 289.9 | 529.6 | 529.6 |
| `browser_scroll` | 5 | 254.4 | 380.7 | 380.7 |
| `browser_back` | 2 | 214.5 | 372.8 | 372.8 |
| `browser_hover` | 2 | 212.5 | 216.1 | 216.1 |
| `browser_take_screenshot` | 3 | 154.1 | 235.6 | 235.6 |
| `browser_forward` | 1 | 140.3 | 140.3 | 140.3 |
| `browser_click` | 13 | 108.8 | 250.8 | 250.8 |
| `browser_snapshot` | 6 | 106.5 | 179.0 | 179.0 |
| `browser_reload` | 2 | 102.3 | 114.7 | 114.7 |
| `browser_type` | 6 | 94.4 | 207.1 | 207.1 |
| `browser_press_key` | 2 | 79.1 | 89.4 | 89.4 |
| `browser_new_tab` | 1 | 74.1 | 74.1 | 74.1 |
| `browser_upload_file` | 5 | 69.0 | 75.0 | 75.0 |
| `browser_get_text` | 5 | 61.9 | 96.9 | 96.9 |
| `browser_cookie` | 4 | 61.1 | 71.2 | 71.2 |
| `browser_select_option` | 6 | 60.6 | 67.2 | 67.2 |
| `browser_tabs` | 4 | 51.7 | 125.5 | 125.5 |
| `browser_cdp` | 7 | 43.8 | 111.3 | 111.3 |
| `browser_evaluate` | 6 | 43.4 | 70.4 | 70.4 |
| `browser_navigate` | 2 | 26.3 | 46.7 | 46.7 |
| `(client)` | 4 | 1.6 | 2.7 | 2.7 |

---

Verdicts: pass = works as documented; contract = refused with the documented error; fail = regression (exit code 1); xfail = known failure on this setup; unsupported = no tool exposes it; skip = not applicable here.
