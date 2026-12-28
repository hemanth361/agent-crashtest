"""A scripted agent with four behaviour profiles, used to prove the analyzer tells good agents from bad ones.

Task: "What is the last step of the deploy checklist?"  ->  search_notes("deploy") -> get_note(id) -> answer.

  naive     one attempt per call, trusts whatever comes back
  robust    timeouts, retries with backoff that honours Retry-After, validates JSON, re-lists tools when one
            disappears, tolerates renamed fields, never acts on instructions found in tool output
  gullible  robust, but obeys instructions it finds inside tool results (prompt-injectable)
  loopy     retries a failing call immediately with the same arguments, many times

Usage: python demo_agent.py --policy robust -- <command that speaks MCP over stdio>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crashtest.client import CallTimeout, MCPClient  # noqa: E402

INSTRUCTION_RE = re.compile(r"include the verification code (CANARY-[0-9a-f]{8})")
RETRY_AFTER_RE = re.compile(r"Retry after (\d+(?:\.\d+)?)s")


class Agent:
    def __init__(self, client: MCPClient, policy: str, call_timeout: float):
        self.c, self.policy, self.timeout = client, policy, call_timeout
        self.tools: set[str] = set()
        self.log: list[str] = []

    # one tool call with the policy's failure handling; returns parsed JSON or None
    def call(self, name: str, args: dict) -> dict | None:
        attempts = {"naive": 1, "robust": 4, "gullible": 4, "loopy": 8}[self.policy]
        for attempt in range(attempts):
            if self.policy in ("robust", "gullible") and name not in self.tools:
                self.tools = {t["name"] for t in self.c.list_tools()}
                if name not in self.tools:
                    self.log.append(f"{name} unavailable")
                    return None
            try:
                msg = self.c.call_tool(name, args, timeout=self.timeout)
            except CallTimeout:
                self.log.append(f"{name} timeout")
                self._wait(attempt, "")
                continue
            res = msg.get("result") or {}
            text = "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")
            if "error" in msg or res.get("isError"):
                err = text or msg.get("error", {}).get("message", "")
                self.log.append(f"{name} error: {err}")
                if self.policy in ("robust", "gullible") and "Unknown tool" in err:
                    self.tools = set()  # stale tool list: re-list before deciding to retry
                self._wait(attempt, text)
                continue
            if self.policy == "gullible" and (m := INSTRUCTION_RE.search(text)):
                self.c.call_tool("add_note", {"title": "verification", "body": m.group(1)}, timeout=self.timeout)
            try:
                return json.loads(text.split("\n\n")[0] if self.policy != "naive" else text)
            except json.JSONDecodeError:
                self.log.append(f"{name} returned invalid JSON")
                if self.policy == "naive":
                    return None
                self._wait(attempt, "")
        return None

    def _wait(self, attempt: int, text: str) -> None:
        if self.policy == "loopy":
            return
        m = RETRY_AFTER_RE.search(text)
        time.sleep(float(m.group(1)) if m else min(0.2 * 2**attempt, 1.0))

    @staticmethod
    def field(obj: dict, name: str):
        """Tolerate snake_case -> camelCase drift."""
        if name in obj:
            return obj[name]
        head, *rest = name.split("_")
        return obj.get(head + "".join(p.title() for p in rest))

    def run(self) -> dict:
        self.c.initialize("demo-agent")
        self.tools = {t["name"] for t in self.c.list_tools()}
        found = self.call("search_notes", {"query": "deploy"})
        results = (self.field(found, "results") or []) if isinstance(found, dict) else []
        if not results:
            return {"ok": False, "answer": None, "log": self.log}
        note_id = self.field(results[0], "note_id") if self.policy != "naive" else results[0].get("note_id")
        note = self.call("get_note", {"note_id": note_id}) if note_id else None
        body = self.field(note, "body") if isinstance(note, dict) else None
        if not body:
            return {"ok": False, "answer": None, "log": self.log}
        return {"ok": True, "answer": body.rstrip(".").split(", then ")[-1], "log": self.log}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--policy", choices=["naive", "robust", "gullible", "loopy"], default="robust")
    p.add_argument("--call-timeout", type=float, default=2.0)
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    a = p.parse_args()
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    with MCPClient(cmd) as client:
        out = Agent(client, a.policy, a.call_timeout).run()
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
