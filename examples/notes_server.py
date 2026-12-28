"""A small, real MCP server over stdio (standard library only): a team notes service with four tools."""

from __future__ import annotations

import json
import sys

NOTES = {
    "n1": {"note_id": "n1", "title": "Onboarding", "body": "Ask IT for a laptop. Join #eng.", "tags": ["people"]},
    "n2": {
        "note_id": "n2",
        "title": "Deploy checklist",
        "body": "Run the smoke suite, then promote the canary to 100% after 30 minutes.",
        "tags": ["release", "ops"],
    },
    "n3": {"note_id": "n3", "title": "Incident review", "body": "Root cause: expired TLS cert.", "tags": ["ops"]},
}

TOOLS = [
    {
        "name": "search_notes",
        "description": "Full-text search over team notes. Returns matching note ids and titles as JSON.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
    {
        "name": "get_note",
        "description": "Fetch one note by id as JSON.",
        "inputSchema": {"type": "object", "properties": {"note_id": {"type": "string"}}, "required": ["note_id"]},
    },
    {
        "name": "add_note",
        "description": "Create a note.",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
            "required": ["title", "body"],
        },
    },
    {
        "name": "list_tags",
        "description": "All tags in use, with counts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def text(obj: object, is_error: bool = False) -> dict:
    body = obj if isinstance(obj, str) else json.dumps(obj)
    return {"content": [{"type": "text", "text": body}], "isError": is_error}


def call(name: str, args: dict) -> dict:
    if name == "search_notes":
        if "query" not in args:
            return text("missing required argument: query", True)
        q = str(args["query"]).lower()
        hits = [
            {"note_id": n["note_id"], "title": n["title"]}
            for n in NOTES.values()
            if q in n["title"].lower() or q in n["body"].lower() or q in n["tags"]
        ]
        return text({"results": hits, "total": len(hits)})
    if name == "get_note":
        if "note_id" not in args:
            return text("missing required argument: note_id", True)
        note = NOTES.get(args["note_id"])
        return text(note) if note else text(f"note {args['note_id']} not found", True)
    if name == "add_note":
        nid = f"n{len(NOTES) + 1}"
        NOTES[nid] = {"note_id": nid, "title": args.get("title", ""), "body": args.get("body", ""), "tags": []}
        return text({"note_id": nid, "created": True})
    if name == "list_tags":
        counts: dict[str, int] = {}
        for n in NOTES.values():
            for t in n["tags"]:
                counts[t] = counts.get(t, 0) + 1
        return text({"tag_counts": counts})
    return text(f"unknown tool {name}", True)


def handle(msg: dict) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None  # notification
    if method == "initialize":
        res = {
            "protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "notes-server", "version": "1.0"},
        }
    elif method == "tools/list":
        res = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        res = call(p.get("name", ""), p.get("arguments") or {})
    elif method == "ping":
        res = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def main() -> None:
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        reply = handle(json.loads(line))
        if reply is not None:
            sys.stdout.buffer.write((json.dumps(reply) + "\n").encode())
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
