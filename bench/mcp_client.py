"""A small MCP Streamable HTTP client for driving browser_use_cdp end to end.

Deliberately dependency-free (stdlib only): the benchmark must be able to run
from the host, inside the container, or in a bare CI job without installing the
MCP SDK. It speaks exactly the transport browser_use_cdp exposes: JSON-RPC over
POST /mcp with the Mcp-Session-Id header handed back by initialize.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any


class MCPError(RuntimeError):
    """A JSON-RPC error or MCP tool failure returned by the server itself."""


@dataclass
class ToolResult:
    """The decoded MCP tools/call result plus the wall-clock cost."""

    # Plain text bodies joined in order; image content is summarized, not inlined.
    text: str
    # Raw MCP content items, so assertions can inspect image payloads.
    content: list[dict] = field(default_factory=list)
    is_error: bool = False
    elapsed_ms: float = 0.0

    def json(self) -> Any:
        """Parse the text body as JSON, raising MCPError when it is not JSON."""
        try:
            return json.loads(self.text)
        except json.JSONDecodeError as e:
            raise MCPError(f"tool result is not JSON ({e}): {self.text[:400]}") from e


_PLAIN_HTTP_ERROR = "connection refused/unreachable"


def describe_unreachable(url: str, error: Exception) -> str:
    """Turn a transport failure into an actionable message."""
    reason = getattr(error, "reason", error)
    return (
        f"cannot reach the MCP endpoint {url}: {reason}\n"
        f"  start the server first:  docker compose up -d  (then curl {url.replace('/mcp', '/health')})\n"
        f"  or point the benchmark elsewhere:  --base-url http://host:port/mcp"
    )


class MCPClient:
    def __init__(self, base_url: str, timeout: float = 60.0):
        self.base_url = base_url
        self.timeout = timeout
        self.session_id: str | None = None
        self.server_info: dict = {}
        self.protocol: str | None = None

    # -- transport ---------------------------------------------------------
    def _post(self, payload: dict, extra_headers: dict | None = None) -> tuple[dict, dict]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if extra_headers:
            headers.update(extra_headers)
        request = urllib.request.Request(
            self.base_url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
                response_headers = dict(response.headers)
                raw = response.read()
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            status = e.code
            response_headers = dict(e.headers or {})
            raw = e.read()
            content_type = (e.headers or {}).get("Content-Type", "")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise MCPError(describe_unreachable(self.base_url, e)) from e

        if status >= 400:
            raise MCPError(f"HTTP {status} from {self.base_url}: {raw[:500].decode('utf-8', 'replace')}")
        if not raw:
            return {}, response_headers

        if "text/event-stream" in content_type:
            # The Streamable HTTP transport may answer as SSE: collect data lines
            # and take the one JSON-RPC message the server emits per request.
            messages: list[dict] = []
            for line in raw.decode("utf-8", "replace").splitlines():
                if line.startswith("data:"):
                    try:
                        messages.append(json.loads(line[5:].strip()))
                    except json.JSONDecodeError:
                        pass
            if not messages:
                raise MCPError(f"SSE response had no data event: {raw[:400]!r}")
            return messages[-1], response_headers
        return json.loads(raw), response_headers

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        payload = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method}
        if params is not None:
            payload["params"] = params
        message, headers = self._post(payload)
        if "error" in message:
            error = message["error"]
            raise MCPError(f"{method} failed ({error.get('code')}): {error.get('message')}")
        return message.get("result", {}), headers

    # -- lifecycle ---------------------------------------------------------
    def initialize(self) -> dict:
        result, headers = self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "browser-use-cdp-benchmark", "version": "1.0"},
        })
        session_id = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")
        if not session_id:
            raise MCPError("server did not return an Mcp-Session-Id header")
        self.session_id = session_id
        self.server_info = result.get("serverInfo", {})
        self.protocol = result.get("protocolVersion")
        # Client-to-server notification; the server answers 202 with no body.
        self.notify("notifications/initialized")
        return result

    def notify(self, method: str, params: dict | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._post(payload)

    def list_tools(self) -> list[dict]:
        result, _ = self._rpc("tools/list")
        return result.get("tools", [])

    def close(self) -> None:
        if not self.session_id:
            return
        request = urllib.request.Request(
            self.base_url, headers={"Mcp-Session-Id": self.session_id}, method="DELETE",
        )
        try:
            urllib.request.urlopen(request, timeout=5).close()
        except (urllib.error.URLError, TimeoutError, OSError):
            pass

    # -- tools -------------------------------------------------------------
    def call(self, tool: str, arguments: dict | None = None) -> ToolResult:
        """Invoke one tool. Transport errors raise MCPError; tool errors are data."""
        started = time.perf_counter()
        result, _ = self._rpc("tools/call", {"name": tool, "arguments": arguments or {}})
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        content = result.get("content") or []
        text_parts: list[str] = []
        for item in content:
            if item.get("type") == "text":
                text_parts.append(item.get("text", ""))
            elif item.get("type") == "image":
                # Never inline base64 into the benchmark text: it is megabytes.
                size = len(item.get("data") or "")
                text_parts.append(f"<image {item.get('mimeType')} base64 chars={size}>")
            else:
                text_parts.append(json.dumps(item))
        return ToolResult(
            text="\n".join(text_parts),
            content=content,
            is_error=bool(result.get("isError")),
            elapsed_ms=elapsed_ms,
        )
