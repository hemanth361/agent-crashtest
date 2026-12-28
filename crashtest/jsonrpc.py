"""JSON-RPC 2.0 helpers for MCP's stdio transport (one JSON object per line)."""

from __future__ import annotations

import json
from typing import Any

Message = dict[str, Any]


class FramingError(ValueError):
    pass


def decode(line: bytes | str) -> Message:
    text = line.decode("utf-8") if isinstance(line, bytes) else line
    text = text.strip()
    if not text:
        raise FramingError("empty line")
    try:
        msg = json.loads(text)
    except json.JSONDecodeError as e:
        raise FramingError(f"invalid JSON: {e}") from e
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        raise FramingError("not a JSON-RPC 2.0 object")
    return msg


def encode(msg: Message) -> bytes:
    # MCP stdio: messages are newline-delimited and must not contain embedded newlines
    return (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def is_request(msg: Message) -> bool:
    return "method" in msg and "id" in msg


def is_notification(msg: Message) -> bool:
    return "method" in msg and "id" not in msg


def is_response(msg: Message) -> bool:
    return "method" not in msg and "id" in msg and ("result" in msg or "error" in msg)


def request(id_: int | str, method: str, params: dict[str, Any] | None = None) -> Message:
    msg: Message = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def result(id_: int | str | None, value: Any) -> Message:
    return {"jsonrpc": "2.0", "id": id_, "result": value}


def error(id_: int | str | None, code: int, message: str, data: Any = None) -> Message:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": err}


def tool_result(id_: int | str | None, text: str, is_error: bool = False) -> Message:
    """An MCP tools/call result carrying one text block."""
    return result(id_, {"content": [{"type": "text", "text": text}], "isError": is_error})


def tool_text(msg: Message) -> str:
    """Concatenated text blocks of a tools/call result ('' if none)."""
    res = msg.get("result") or {}
    return "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
