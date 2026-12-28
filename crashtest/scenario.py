"""Declarative chaos scenarios: which calls to break, how, and how often (seeded, reproducible)."""

from __future__ import annotations

import fnmatch
import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REQUEST_FAULTS = {"error", "rate_limit", "timeout"}  # answered by the proxy; server never sees the call
RESPONSE_FAULTS = {"latency", "corrupt", "truncate", "empty", "schema_drift", "inject"}
LIST_FAULTS = {"tool_vanish", "schema_drift"}  # applied to tools/list responses
ALL_FAULTS = REQUEST_FAULTS | RESPONSE_FAULTS | {"tool_vanish"}


class ScenarioError(ValueError):
    pass


@dataclass
class Rule:
    fault: str
    tool: str = "*"  # glob on tool name
    method: str = "tools/call"
    probability: float = 1.0
    after: int = 0  # skip the first N matching calls
    times: int | None = None  # inject at most N times
    params: dict[str, Any] = field(default_factory=dict)
    name: str = ""
    # runtime counters
    matched: int = field(default=0, repr=False)
    fired: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        if self.fault not in ALL_FAULTS:
            raise ScenarioError(f"unknown fault {self.fault!r}; choose from {sorted(ALL_FAULTS)}")
        if self.method not in ("tools/call", "tools/list"):
            raise ScenarioError(f"rules can target tools/call or tools/list, not {self.method!r}")
        if self.method == "tools/list" and self.fault not in LIST_FAULTS:
            raise ScenarioError(f"{self.fault} cannot apply to tools/list (use {sorted(LIST_FAULTS)})")
        if self.method == "tools/call" and self.fault == "tool_vanish":
            raise ScenarioError("tool_vanish applies to tools/list")
        if not 0.0 <= self.probability <= 1.0:
            raise ScenarioError(f"probability must be in [0, 1], got {self.probability}")
        if self.after < 0 or (self.times is not None and self.times < 0):
            raise ScenarioError("after and times must be >= 0")
        self.name = self.name or f"{self.fault}:{self.tool}"

    def matches(self, method: str, tool: str | None) -> bool:
        if method != self.method:
            return False
        return self.method == "tools/list" or fnmatch.fnmatchcase(tool or "", self.tool)


@dataclass
class Scenario:
    rules: list[Rule]
    seed: int | str = 0
    name: str = "scenario"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Scenario:
        if not isinstance(data, dict):
            raise ScenarioError("scenario must be a mapping")
        unknown = set(data) - {"seed", "rules", "name", "description"}
        if unknown:
            raise ScenarioError(f"unknown scenario keys: {sorted(unknown)}")
        rules = []
        for i, r in enumerate(data.get("rules") or []):
            if not isinstance(r, dict) or "fault" not in r:
                raise ScenarioError(f"rule {i} needs a 'fault'")
            r = dict(r)
            match = r.pop("match", {}) or {}
            bad = set(r) - {"fault", "probability", "after", "times", "params", "name"}
            if bad:
                raise ScenarioError(f"rule {i}: unknown keys {sorted(bad)}")
            rules.append(Rule(tool=match.get("tool", "*"), method=match.get("method", "tools/call"), **r))
        return cls(rules=rules, seed=data.get("seed", 0), name=data.get("name", "scenario"))

    @classmethod
    def load(cls, path: str | Path) -> Scenario:
        p = Path(path)
        text = p.read_text(encoding="utf-8")
        if p.suffix in (".yaml", ".yml"):
            try:
                import yaml
            except ImportError as e:  # pragma: no cover - exercised only without pyyaml
                raise ScenarioError("YAML scenarios need `pip install pyyaml` (or use .json)") from e
            data = yaml.safe_load(text)
        else:
            data = json.loads(text)
        sc = cls.from_dict(data)
        if sc.name == "scenario":
            sc.name = p.stem
        return sc

    @classmethod
    def none(cls) -> Scenario:
        return cls(rules=[], name="no-faults")

    def decide(self, method: str, tool: str | None) -> tuple[int, Rule, random.Random] | None:
        """First rule that fires for this call. Deterministic per (seed, rule, match count): see D5."""
        for idx, rule in enumerate(self.rules):
            if not rule.matches(method, tool):
                continue
            n = rule.matched
            rule.matched += 1
            if n < rule.after or (rule.times is not None and rule.fired >= rule.times):
                continue
            rng = random.Random(f"{self.seed}:{idx}:{n}")
            if rng.random() < rule.probability:
                rule.fired += 1
                return idx, rule, rng
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "seed": self.seed,
            "rules": [
                {"name": r.name, "fault": r.fault, "tool": r.tool, "method": r.method, "probability": r.probability}
                for r in self.rules
            ],
        }
