"""Cassette = trace (D8): one JSONL file, a header line then one line per engine event."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, TextIO

FORMAT_VERSION = 1


class Recorder:
    def __init__(self, path: str | Path | None, header: dict[str, Any] | None = None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._seq = 0
        self._t0 = time.monotonic()
        self._fh: TextIO | None = None
        self.events: list[dict[str, Any]] = []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("w", encoding="utf-8", newline="\n")
        self._write({"type": "header", "version": FORMAT_VERSION, **(header or {})})

    def _write(self, obj: dict[str, Any]) -> None:
        if self._fh:
            self._fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self._fh.flush()

    def __call__(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._seq += 1
            rec = {"type": "event", "seq": self._seq, "t": round(time.monotonic() - self._t0, 4), **event}
            self.events.append(rec)
            self._write(rec)

    def close(self) -> None:
        with self._lock:
            if self._fh:
                self._fh.close()
                self._fh = None


def load(path: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    header: dict[str, Any] = {}
    events = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}:{n}: invalid JSON in cassette: {e}") from e
        if obj.get("type") == "header":
            header = obj
        elif obj.get("type") == "event":
            events.append(obj)
    if header.get("version") not in (None, FORMAT_VERSION):
        raise ValueError(f"unsupported cassette version {header.get('version')}")
    return header, events
