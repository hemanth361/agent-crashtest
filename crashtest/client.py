"""Minimal synchronous MCP stdio client with per-call timeouts. Used by the demo agent, tests and the pytest plugin."""

from __future__ import annotations

import itertools
import queue
import subprocess
import threading
from typing import Any

from . import jsonrpc
from .jsonrpc import Message

PROTOCOL_VERSION = "2025-06-18"


class CallTimeout(TimeoutError):
    pass


class MCPClient:
    def __init__(self, cmd: list[str], env: dict[str, str] | None = None, cwd: str | None = None):
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=cwd)
        self._ids = itertools.count(1)
        self._waiters: dict[Any, queue.Queue[Message]] = {}
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            if not line.strip():
                continue
            try:
                msg = jsonrpc.decode(line)
            except jsonrpc.FramingError:
                continue
            with self._lock:
                q = self._waiters.get(msg.get("id"))
            if q:
                q.put(msg)

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> Message:
        rid = next(self._ids)
        q: queue.Queue[Message] = queue.Queue()
        with self._lock:
            self._waiters[rid] = q
        assert self.proc.stdin
        self.proc.stdin.write(jsonrpc.encode(jsonrpc.request(rid, method, params)))
        self.proc.stdin.flush()
        try:
            return q.get(timeout=timeout)
        except queue.Empty as e:
            raise CallTimeout(f"{method} timed out after {timeout}s") from e
        finally:
            with self._lock:
                self._waiters.pop(rid, None)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: Message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin
        self.proc.stdin.write(jsonrpc.encode(msg))
        self.proc.stdin.flush()

    def initialize(self, name: str = "crashtest-client") -> Message:
        res = self.request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": name, "version": "0.1"}},
        )
        self.notify("notifications/initialized")
        return res

    def list_tools(self, timeout: float = 10.0) -> list[dict[str, Any]]:
        res = self.request("tools/list", {}, timeout=timeout)
        return (res.get("result") or {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 10.0) -> Message:
        return self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)

    def close(self, timeout: float = 10.0) -> int:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            return self.proc.wait()

    def __enter__(self) -> MCPClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
