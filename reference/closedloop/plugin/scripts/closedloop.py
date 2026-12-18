"""Read-only ClosedLoop client for gate scripts.

Gates verify ClosedLoop documents themselves instead of trusting a snapshot an
agent wrote. This talks to the ClosedLoop MCP endpoint over streamable HTTP with
CLOSEDLOOP_API_KEY as a bearer token, and refuses any tool outside READ_TOOLS
before a request leaves the process.
"""
import itertools
import json
import os
import time
import urllib.error
import urllib.request

MCP_URL = os.environ.get("CLOSEDLOOP_MCP_URL", "https://mcp.closedloop.ai/mcp")
PROTOCOL_VERSION = "2025-06-18"
READ_TOOLS = frozenset({"get-document", "get-document-content", "list-document-versions",
                        "list-artifact-links", "list-tags", "search", "get-document-comments"})
# Writes are opt-in per client (Client(write=True)) and never retried after the request was sent,
# so a timeout cannot create a document or a link twice.
WRITE_TOOLS = frozenset({"create-document", "create-document-version", "create-artifact-link", "update-document",
                         "create-document-thread"})
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class ClosedLoopError(RuntimeError):
    pass


def _parse_sse(body):
    for line in body.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    if body.strip():
        return json.loads(body)
    raise ClosedLoopError("empty response from the MCP endpoint")


class Client:
    def __init__(self, api_key=None, timeout=60, retries=4, write=False):
        self.key = api_key or os.environ.get("CLOSEDLOOP_API_KEY")
        if not self.key:
            raise ClosedLoopError("CLOSEDLOOP_API_KEY is not set")
        self.timeout, self.retries, self.write = timeout, retries, write
        self.session = None
        self.ids = itertools.count(1)

    def _post(self, message):
        headers = {"Authorization": "Bearer " + self.key, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["mcp-session-id"] = self.session
        req = urllib.request.Request(MCP_URL, data=json.dumps(message).encode(), headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.headers.get("mcp-session-id"), resp.read().decode()

    def connect(self):
        self.session = None
        sid, _ = self._post({"jsonrpc": "2.0", "id": next(self.ids), "method": "initialize",
                             "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                        "clientInfo": {"name": "delivery-gates", "version": "0.1.0"}}})
        if not sid:
            raise ClosedLoopError("initialize returned no mcp-session-id")
        self.session = sid
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, tool, **arguments):
        writing = tool in WRITE_TOOLS
        if tool not in READ_TOOLS and not (writing and self.write):
            raise ClosedLoopError(f"{tool!r} is not in the allowlist of this client")
        if not self.session:
            self.connect()
        last = None
        for attempt in range(1 if writing else self.retries):
            if attempt:
                time.sleep(min(20, 1.5 * 2 ** attempt))
            try:
                _, body = self._post({"jsonrpc": "2.0", "id": next(self.ids), "method": "tools/call",
                                      "params": {"name": tool, "arguments": arguments}})
            except urllib.error.HTTPError as e:
                last = e
                if e.code in (400, 404):
                    self.connect()
                    continue
                if e.code in RETRY_STATUS:
                    continue
                raise ClosedLoopError(f"{tool}: HTTP {e.code}") from e
            except urllib.error.URLError as e:
                last = e
                continue
            msg = _parse_sse(body)
            if "error" in msg:
                raise ClosedLoopError(f"{tool}: {msg['error']}")
            result = msg.get("result") or {}
            if result.get("isError"):
                raise ClosedLoopError(f"{tool}: {result.get('content')}")
            text = next((b["text"] for b in result.get("content") or [] if b.get("type") == "text"), None)
            if text is None:
                raise ClosedLoopError(f"{tool}: no text content")
            return json.loads(text)
        raise ClosedLoopError(f"{tool} failed after {self.retries} attempts: {last}")

    def content(self, slug, version=None):
        """Return (text, version, sha256) of one immutable version of a document."""
        args = {"documentId": slug}
        if version:
            args["version"] = version
        parts, meta = [], None
        while True:
            r = self.call("get-document-content", **args)
            meta = r
            parts.append(r.get("content") or "")
            if not r.get("nextCursor"):
                break
            args = {"documentId": slug, "cursor": r["nextCursor"]}
        return "".join(parts), meta["resolvedVersion"], meta["contentSha256"]
