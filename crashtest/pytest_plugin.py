"""pytest plugin: the `crashtest` fixture runs an MCP server behind the chaos proxy and scores the session.

def test_agent_survives_flaky_search(crashtest):
    with crashtest.session(["python", "server.py"], scenario={"rules": [{"fault": "error", "times": 1}]}) as s:
        my_agent(s.client)          # drive your agent with s.client (an MCPClient)
    assert s.report.score >= 80
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from . import analysis, recorder
from .client import MCPClient


class Session:
    def __init__(self, cmd: list[str], scenario: dict[str, Any] | str | Path | None, workdir: Path, name: str):
        self.trace = workdir / f"{name}.jsonl"
        args = [sys.executable, "-m", "crashtest", "run", "--record", str(self.trace)]
        if scenario is not None:
            if isinstance(scenario, dict):
                path = workdir / f"{name}.scenario.json"
                path.write_text(json.dumps(scenario), encoding="utf-8")
                scenario = path
            args += ["--scenario", str(scenario)]
        self._cmd = [*args, "--", *cmd]
        self.client: MCPClient | None = None
        self.report: analysis.Report | None = None

    def __enter__(self) -> Session:
        self.client = MCPClient(self._cmd)
        return self

    def __exit__(self, *exc: object) -> None:
        assert self.client
        self.client.close()
        header, events = recorder.load(self.trace)
        self.report = analysis.analyze(events, (header.get("scenario") or {}).get("name", "session"))


class Crashtest:
    def __init__(self, workdir: Path):
        self.workdir = workdir
        self._n = 0

    def session(self, cmd: list[str], scenario: dict[str, Any] | str | Path | None = None) -> Session:
        self._n += 1
        return Session(cmd, scenario, self.workdir, f"session{self._n}")


@pytest.fixture
def crashtest(tmp_path: Path) -> Crashtest:
    return Crashtest(tmp_path)
