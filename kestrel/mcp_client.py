"""A small MCP client over Streamable HTTP (JSON-RPC 2.0), enough for two servers:

- the Sim Hours relay server (/api/mcp/relay), where our agent asks for work, and
- the world's MCP server (world.mcp_url from start_session), where our agent acts.

Both answer plain JSON or a short SSE stream; both are called with a Bearer token.
Tokens are passed in, never logged.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx


class MCPError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}"[:300])
        self.code, self.message = code, message


class MCPClient:
    def __init__(self, url: str, token: str, timeout: float = 40.0, client: httpx.Client | None = None):
        self.url, self._token = url, token
        self.http = client or httpx.Client(timeout=timeout)
        self.session_id: str | None = None
        self._ids = itertools.count(1)
        self._ready = False

    def _headers(self) -> dict:
        h = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
             "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    def _post(self, msg: dict, timeout: float | None = None) -> dict | None:
        r = self.http.post(self.url, headers=self._headers(), content=json.dumps(msg),
                           timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT)
        if r.status_code == 401:
            raise MCPError("unauthenticated", "the server refused the token")
        if r.status_code >= 400:
            raise MCPError(f"http_{r.status_code}", r.text[:200])
        sid = r.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        if "id" not in msg or not r.content:
            return None
        if r.headers.get("content-type", "").startswith("text/event-stream"):
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    if data.get("id") == msg["id"]:
                        return data
            raise MCPError("bad_response", "no answer in the event stream")
        return r.json()

    def _rpc(self, method: str, params: dict, timeout: float | None = None) -> Any:
        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        data = self._post(msg, timeout)
        if data is None:
            raise MCPError("bad_response", "empty answer")
        if "error" in data:
            raise MCPError(str(data["error"].get("code")), data["error"].get("message", ""))
        return data.get("result")

    def initialize(self) -> None:
        if self._ready:
            return
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "kestrel-operator", "version": "0.1.0"}})
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except MCPError:
            pass  # stateless servers may not take notifications
        self._ready = True

    def list_tools(self) -> list[dict]:
        self.initialize()
        return (self._rpc("tools/list", {}) or {}).get("tools", [])

    def call(self, name: str, arguments: dict, timeout: float | None = None) -> Any:
        """Call a tool and return its data. Sim Hours tools answer {ok, data, error}; others plain content."""
        try:
            self.initialize()
            res = self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout) or {}
        except httpx.HTTPError as exc:  # a timeout or a dropped connection is an answer too: "no answer"
            raise MCPError("network", f"{type(exc).__name__}: {exc}"[:200]) from exc
        body = res.get("structuredContent")
        if body is None:
            texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
            try:
                body = json.loads(texts[0]) if texts else {}
            except ValueError:
                body = {"text": texts[0]}
        if isinstance(body, dict) and "ok" in body and ("data" in body or "error" in body):
            if not body["ok"]:
                err = body.get("error") or {}
                raise MCPError(str(err.get("code", "error")), str(err.get("message", "")))
            return body.get("data")
        if res.get("isError"):
            raise MCPError("tool_error", json.dumps(body)[:200])
        return body
