"""stdio proxy: client <-> ChaosEngine <-> upstream. Threads, not asyncio (D3)."""

from __future__ import annotations

import sys
import threading
from typing import BinaryIO

from . import jsonrpc
from .engine import TO_CLIENT, Action, ChaosEngine
from .upstream import ReplayUpstream, SubprocessUpstream


class StdioProxy:
    def __init__(
        self,
        engine: ChaosEngine,
        upstream: SubprocessUpstream | ReplayUpstream,
        client_in: BinaryIO | None = None,
        client_out: BinaryIO | None = None,
    ):
        self.engine = engine
        self.upstream = upstream
        self.client_in = client_in or sys.stdin.buffer
        self.client_out = client_out or sys.stdout.buffer
        self._out_lock = threading.Lock()
        self._done = threading.Event()
        self._timers: list[threading.Timer] = []

    def _to_client(self, msg: jsonrpc.Message) -> None:
        with self._out_lock:
            try:
                self.client_out.write(jsonrpc.encode(msg))
                self.client_out.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._done.set()

    def _dispatch(self, actions: list[Action]) -> None:
        for a in actions:
            send = self._to_client if a.target == TO_CLIENT else self.upstream.send
            if a.delay_s > 0:
                t = threading.Timer(a.delay_s, send, args=(a.message,))
                t.daemon = True
                self._timers.append(t)
                t.start()
            else:
                send(a.message)

    def _client_loop(self) -> None:
        for line in self.client_in:
            if not line.strip():
                continue
            try:
                msg = jsonrpc.decode(line)
            except jsonrpc.FramingError as e:
                self._to_client(jsonrpc.error(None, -32700, f"Parse error: {e}"))
                continue
            self._dispatch(self.engine.on_client_message(msg))
        self._done.set()  # client closed stdin

    def run(self) -> int:
        self.upstream.start(lambda m: self._dispatch(self.engine.on_server_message(m)), self._done.set)
        threading.Thread(target=self._client_loop, name="client-reader", daemon=True).start()
        self._done.wait()
        for t in self._timers:
            t.join(timeout=10)  # let in-flight delayed replies land before exit
        code = self.upstream.close()
        return code or 0
