"""Upstreams the proxy can talk to: a real MCP server subprocess, or a recorded cassette (replay)."""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
from collections import defaultdict, deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import jsonrpc, recorder
from .jsonrpc import Message

OnMessage = Callable[[Message], None]


class SubprocessUpstream:
    """Spawns the MCP server and pumps its stdout lines to a callback on a thread (D3)."""

    def __init__(self, cmd: list[str], env: dict[str, str] | None = None, cwd: str | None = None):
        if not cmd:
            raise ValueError("no server command given")
        self.cmd = cmd
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,  # server logs pass straight through to our stderr
            env={**os.environ, **(env or {})},
            cwd=cwd,
        )
        self._lock = threading.Lock()

    def start(self, on_message: OnMessage, on_close: Callable[[], None]) -> None:
        def pump() -> None:
            assert self.proc.stdout
            for line in self.proc.stdout:
                if not line.strip():
                    continue
                try:
                    on_message(jsonrpc.decode(line))
                except jsonrpc.FramingError as e:
                    print(f"crashtest: dropped bad line from server: {e}", file=sys.stderr)
            on_close()

        threading.Thread(target=pump, name="upstream-reader", daemon=True).start()

    def send(self, msg: Message) -> None:
        with self._lock:
            if self.proc.stdin and not self.proc.stdin.closed:
                try:
                    self.proc.stdin.write(jsonrpc.encode(msg))
                    self.proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass

    def close(self, timeout: float = 5.0) -> int | None:
        with self._lock:
            if self.proc.stdin and not self.proc.stdin.closed:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            return self.proc.wait(timeout=timeout)


class ReplayUpstream:
    """Serves responses recorded in a cassette instead of running the server (D8).

    tools/call is matched by tool name + canonical arguments; if the exact arguments were never recorded,
    the next unused recording for that tool is served and the call is counted as a fuzzy match. Calls to
    tools never recorded get a tool error and count as misses.
    """

    def __init__(self, cassette: str | Path, strict: bool = False):
        self.header, events = recorder.load(cassette)
        self.strict = strict
        requests: dict[Any, Message] = {}
        self.exact: dict[tuple[str, str], deque[Any]] = defaultdict(deque)
        self.by_tool: dict[str, deque[Any]] = defaultdict(deque)
        self.by_method: dict[str, Any] = {}
        for ev in events:
            msg = ev.get("message")
            if ev["kind"] == "client" and msg and jsonrpc.is_request(msg):
                requests[msg["id"]] = msg
            elif ev["kind"] == "server" and msg and jsonrpc.is_response(msg) and msg["id"] in requests:
                req = requests.pop(msg["id"])
                payload = msg.get("result") if "result" in msg else {"__error__": msg["error"]}
                if req["method"] == "tools/call":
                    name = req["params"]["name"]
                    key = (name, jsonrpc.canonical(req["params"].get("arguments")))
                    self.exact[key].append(payload)
                    self.by_tool[name].append(payload)
                else:
                    self.by_method.setdefault(req["method"], payload)
        self.stats = {"exact": 0, "fuzzy": 0, "miss": 0}
        self._q: queue.Queue[Message | None] = queue.Queue()

    def start(self, on_message: OnMessage, on_close: Callable[[], None]) -> None:
        def pump() -> None:
            while (msg := self._q.get()) is not None:
                on_message(msg)
            on_close()

        threading.Thread(target=pump, name="replay", daemon=True).start()

    def _respond(self, msg: Message) -> Message | None:
        method = msg["method"]
        if method == "tools/call":
            name = msg["params"]["name"]
            key = (name, jsonrpc.canonical(msg["params"].get("arguments")))
            if self.exact.get(key):
                payload = self.exact[key].popleft()
                if payload in self.by_tool[name]:
                    self.by_tool[name].remove(payload)
                self.stats["exact"] += 1
            elif self.by_tool.get(name) and not self.strict:
                payload = self.by_tool[name].popleft()
                self.stats["fuzzy"] += 1
            else:
                self.stats["miss"] += 1
                return jsonrpc.tool_result(msg["id"], f"crashtest replay: no recording for {name} {key[1]}", True)
        elif method in self.by_method:
            payload = self.by_method[method]
        elif method == "ping":
            payload = {}
        else:
            return jsonrpc.error(msg["id"], -32601, f"crashtest replay: method {method} not in cassette")
        if isinstance(payload, dict) and "__error__" in payload:
            return {"jsonrpc": "2.0", "id": msg["id"], "error": payload["__error__"]}
        return jsonrpc.result(msg["id"], payload)

    def send(self, msg: Message) -> None:
        if jsonrpc.is_request(msg):
            reply = self._respond(msg)
            if reply is not None:
                self._q.put(reply)

    def close(self, timeout: float = 5.0) -> int:
        self._q.put(None)
        return 0
