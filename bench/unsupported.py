"""Capability gaps and known limitations of browser_use_cdp, as benchmark data.

Two different kinds of "not supported" are recorded here so the report can tell
them apart, which is the whole point of the benchmark:

* UNSUPPORTED: no tool exposes the capability at all. It shows up in the report
  matrix as a feature gap. It must be implemented through CDP before a case can
  ever run.
* XFAIL: a tool exists, but the operation is known to fail on the target Chrome
  build or in the current container setup. XFAIL cases are *executed*, so a run
  catches the day the limitation disappears (the case then reports FAIL with a
  "no longer reproduces" note) or worsens.

Every entry is checked at startup: the report fails if it names a tool that
does not exist.
"""
from __future__ import annotations

# Capabilities with no implementing tool. `tool` is None when nothing exists.
UNSUPPORTED = [
    {
        "id": "drag-drop",
        "capability": "Drag and drop (HTML5 drag events or mouse press-move-release)",
        "tool": None,
        "reason": "No browser_drag tool. CDP offers Input.dispatchDragEvent "
                  "(gated by Input.setInterceptDrags) and plain mouse move sequences, "
                  "but neither is wired to a tool.",
    },
    {
        "id": "storage",
        "capability": "localStorage / sessionStorage / IndexedDB inspection and mutation",
        "tool": None,
        "reason": "No storage tool. Readable through browser_evaluate, but there is no "
                  "set/clear/origin-listing contract a client can rely on.",
    },
    {
        "id": "downloads",
        "capability": "Download interception and file retrieval",
        "tool": None,
        "reason": "No download tool. Browser.setDownloadBehavior exists in CDP, but the "
                  "server has no filesystem contract for handing the bytes back.",
    },
    {
        "id": "network-log",
        "capability": "Network request/response inspection and console message capture",
        "tool": None,
        "reason": "Network/Log domains are never enabled and the CDP helper drops events "
                  "(messages without an id are discarded), so request logs and console "
                  "output are not observable through the MCP surface.",
    },
    {
        "id": "dialog-handling",
        "capability": "Native JavaScript dialog (alert/confirm/prompt) accept or dismiss",
        "tool": None,
        "reason": "No browser_handle_dialog tool and Page.javascriptDialogOpening is never "
                  "handled, so a blocking alert stalls later CDP work until Chrome times out.",
    },
    {
        "id": "scroll-inner-container",
        "capability": "Scroll a nested scroll container by ref",
        "tool": "browser_scroll",
        "reason": "browser_scroll always drives window (scrollIntoView/scrollBy/scrollTo); "
                  "an inner overflow container can only move through browser_cdp or "
                  "browser_evaluate.",
    },
    {
        "id": "window-control",
        "capability": "Resize, move or minimize the browser window",
        "tool": None,
        "reason": "Viewport can be emulated with browser_cdp Emulation.setDeviceMetricsOverride, "
                  "but Browser.setWindowBounds has no tool.",
    },
    {
        "id": "bulk-form-fill",
        "capability": "Bulk multi-field form fill in one call",
        "tool": None,
        "reason": "Only per-ref browser_type exists; bulk filling stays an orchestration concern "
                  "of the client.",
    },
    {
        "id": "pdf-export-tool",
        "capability": "First-class PDF export",
        "tool": None,
        "reason": "Page.printToPDF works through browser_cdp (covered by a case), but there is no "
                  "dedicated tool, so the PDF arrives as base64 inside a text body.",
    },
    {
        "id": "highlight-annotation",
        "capability": "Highlight or annotate elements before screenshotting",
        "tool": None,
        "reason": "No overlay/annotation helper; agents must inject CSS through browser_evaluate.",
    },
]

# Operations a tool documents but that are expected to fail on this setup. Each is
# executed as a case; a reproducing failure reports xfail instead of fail.
XFAIL = []

# Substring each xfail detail must contain when it reproduces, so an unrelated
# failure cannot be mistaken for the known one.
XFAIL_EXPECTED: dict[str, str] = {}
