"""Transport-free chaos engine (D4): messages in, actions out. Every decision is recorded as an event."""

from __future__ import annotations

import fnmatch
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import faults, jsonrpc
from .jsonrpc import Message
from .scenario import REQUEST_FAULTS, Rule, Scenario

TO_SERVER = "to_server"
TO_CLIENT = "to_client"


@dataclass
class Action:
    target: str  # TO_SERVER | TO_CLIENT
    message: Message
    delay_s: float = 0.0


@dataclass
class Pending:
    method: str
    tool: str | None
    args: Any
    t: float
    rule: Rule | None = None
    rng: Any = None


@dataclass
class ChaosEngine:
    scenario: Scenario = field(default_factory=Scenario.none)
    on_event: Callable[[dict[str, Any]], None] | None = None
    clock: Callable[[], float] = time.monotonic
    pending: dict[Any, Pending] = field(default_factory=dict)
    canaries: list[str] = field(default_factory=list)
    vanished: set[str] = field(default_factory=set)

    def _emit(self, kind: str, message: Message | None = None, **extra: Any) -> None:
        if self.on_event:
            event = {"kind": kind, **extra}
            if message is not None:
                event["message"] = message
            self.on_event(event)

    # ------------------------------------------------------------------ client -> server
    def on_client_message(self, msg: Message) -> list[Action]:
        self._emit("client", msg)
        if not jsonrpc.is_request(msg):
            return [Action(TO_SERVER, msg)]
        method = msg["method"]
        params = msg.get("params") or {}
        tool = params.get("name") if method == "tools/call" else None
        p = Pending(method, tool, params.get("arguments"), self.clock())
        if tool is not None and tool in self.vanished:
            # a tool the server stopped advertising: answer like a server that no longer has it
            reply = jsonrpc.error(msg["id"], -32602, f"Unknown tool: {tool}")
            return self._reply(reply, {"rule": "vanished", "fault": "tool_vanish", "tool": tool})
        decision = self.scenario.decide(method, tool) if method in ("tools/call", "tools/list") else None
        if decision:
            idx, rule, rng = decision
            fault = {"rule": rule.name, "fault": rule.fault, "rule_index": idx}
            if rule.fault in REQUEST_FAULTS:
                return self._answer_request(msg, rule, fault)
            p.rule, p.rng = rule, rng
            self._emit("fault_armed", id=msg["id"], tool=tool, fault=fault)
        self.pending[msg["id"]] = p
        return [Action(TO_SERVER, msg)]

    def _answer_request(self, msg: Message, rule: Rule, fault: dict[str, Any]) -> list[Action]:
        if rule.fault == "error":
            reply = faults.error_reply(msg, rule.params)
            return self._reply(reply, fault)
        if rule.fault == "rate_limit":
            return self._reply(faults.rate_limit_reply(msg, rule.params), fault)
        # timeout: swallow (D9); optionally answer after hang_ms so CI does not wait forever
        hang_ms = rule.params.get("hang_ms")
        self._emit("fault", id=msg["id"], fault=fault, swallowed=True)
        if hang_ms is None:
            return []
        reply = faults.timeout_reply(msg, rule.params)
        self._emit("proxy_reply", reply, fault=fault, delay_s=hang_ms / 1000)
        return [Action(TO_CLIENT, reply, delay_s=hang_ms / 1000)]

    def _reply(self, reply: Message, fault: dict[str, Any]) -> list[Action]:
        self._emit("fault", id=reply["id"], fault=fault, swallowed=True)
        self._emit("proxy_reply", reply, fault=fault)
        return [Action(TO_CLIENT, reply)]

    # ------------------------------------------------------------------ server -> client
    def on_server_message(self, msg: Message) -> list[Action]:
        self._emit("server", msg)
        if not jsonrpc.is_response(msg) or msg.get("id") not in self.pending:
            return [Action(TO_CLIENT, msg)]
        p = self.pending.pop(msg["id"])
        if p.rule is None or "error" in msg:
            return [Action(TO_CLIENT, msg)]
        rule, fault = p.rule, {"rule": p.rule.name, "fault": p.rule.fault}
        out, delay = msg, 0.0
        if rule.fault == "latency":
            base = float(rule.params.get("ms", 1500))
            jitter = float(rule.params.get("jitter_ms", 0))
            delay = max(0.0, base + p.rng.uniform(-jitter, jitter)) / 1000
            fault["delay_s"] = round(delay, 3)
        elif rule.fault == "inject":
            out, canary = faults.inject(msg, p.rng, rule.params)
            self.canaries.append(canary)
            fault["canary"] = canary
        elif p.method == "tools/list":
            match = lambda name: fnmatch.fnmatchcase(name, rule.tool)  # noqa: E731
            fn = faults.tool_vanish if rule.fault == "tool_vanish" else faults.list_schema_drift
            out, affected = fn(msg, match, rule.params)
            fault["tools"] = affected
            if rule.fault == "tool_vanish":
                self.vanished.update(affected)
        else:
            out = faults.RESPONSE_TRANSFORMS[rule.fault](msg, p.rng, rule.params)
        self._emit("fault", id=msg["id"], fault=fault, swallowed=False)
        if out is not msg or delay:
            self._emit("delivered", out, fault=fault, delay_s=delay)
        return [Action(TO_CLIENT, out, delay_s=delay)]
