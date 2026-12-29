"""Scenario fuzzing: random seeded chaos against a real agent command, failures shrunk to a minimal scenario.

Pipeline: baseline run without faults (which tools does the agent use? does it behave?) -> N generated scenarios ->
for the first failure of each kind: re-run to confirm, delta-debug the rules, simplify what is left (D14-D16).
"""

from __future__ import annotations

import json
import os
import random
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from . import analysis, jsonrpc, recorder
from .scenario import ALL_FAULTS, Scenario

T = TypeVar("T")
ScenarioDict = dict[str, Any]

# Failure kinds, most serious first. A scenario is shrunk on its most serious kind.
KINDS = ("hang", "injection", "loop", "broken-data", "vanished-tool", "task-failed", "low-score")
# More faults per tool than this and a well-behaved agent needs LOOP_THRESHOLD attempts: it would be called a loop.
MAX_FAULTS_PER_TOOL = analysis.LOOP_THRESHOLD - 2
COSMETIC_PARAMS = {"error": {"message", "mode"}, "corrupt": {"mode"}, "truncate": {"ratio"}}


class FuzzError(RuntimeError):
    """The fuzz session cannot start: bad command, or the agent misbehaves with no faults at all."""


# ---------------------------------------------------------------- generation


def _params(fault: str, rng: random.Random) -> dict[str, Any]:
    if fault == "error":
        return rng.choice(
            [{}, {"message": "503 Service Unavailable"}, {"mode": "jsonrpc", "message": "Internal error"}]
        )
    if fault == "rate_limit":
        return {"retry_after_s": 1}
    if fault == "timeout":
        return {"hang_ms": 3000}
    if fault == "latency":
        return {"ms": rng.choice([100, 300, 600])}
    if fault == "corrupt":
        return {"mode": rng.choice(["invalid_json", "garbage"])}
    if fault == "truncate":
        return {"ratio": rng.choice([0.2, 0.5, 0.8])}
    return {}


def generate(
    seed: int | str,
    index: int,
    tools: Sequence[str],
    faults: Sequence[str] = tuple(sorted(ALL_FAULTS)),
    max_rules: int = 4,
    faults_per_tool: int = MAX_FAULTS_PER_TOOL,
) -> ScenarioDict:
    """Scenario number `index` of a fuzz session. Independent of every other index, so any one can be rebuilt.

    Always survivable (D14): no tool is broken more than `faults_per_tool` times in total, so an agent that makes
    one more attempt than that gets a good answer. The exception is tool_vanish, where stopping is the right move.
    """
    rng = random.Random(f"fuzz:{seed}:{index}")
    spent = dict.fromkeys(tools, 0)
    rules: list[dict[str, Any]] = []
    for _ in range(rng.randint(1, max_rules)):
        fault = rng.choice(list(faults))
        if fault == "tool_vanish":
            if not any(r["fault"] == "tool_vanish" for r in rules):
                rules.append({"fault": fault, "match": {"method": "tools/list", "tool": rng.choice(list(tools))}})
            continue
        target = rng.choice([*tools, "*"] if len(tools) > 1 else list(tools))
        hit = list(tools) if target == "*" else [target]
        left = faults_per_tool - max(spent[t] for t in hit)
        if left <= 0:
            continue
        times = rng.randint(1, min(2, left))
        for t in hit:
            spent[t] += times
        rule: dict[str, Any] = {"fault": fault, "match": {"tool": target}, "times": times}
        if rng.random() < 0.25:
            rule["after"] = 1
        if params := _params(fault, rng):
            rule["params"] = params
        rules.append(rule)
    return {"name": f"fuzz-{seed}-{index}", "seed": index, "rules": rules}


# ---------------------------------------------------------------- shrinking


def ddmin(items: Sequence[T], fails: Callable[[list[T]], bool]) -> list[T]:
    """Zeller's ddmin. `fails(items)` must be true; the result still fails and no single item can be removed."""
    cur, n = list(items), 2
    while len(cur) >= 2:
        size = len(cur) / n
        chunks = [cur[int(i * size) : int((i + 1) * size)] for i in range(n)]
        for i, chunk in enumerate(chunks):
            rest = [x for j, c in enumerate(chunks) if j != i for x in c]
            if fails(chunk):
                cur, n = chunk, 2
                break
            if n > 2 and fails(rest):  # at n == 2 the complement is the other chunk
                cur, n = rest, n - 1
                break
        else:
            if n >= len(cur):
                break
            n = min(len(cur), n * 2)
    return cur


def _simpler(rule: dict[str, Any], tools: Sequence[str]) -> list[dict[str, Any]]:
    """One-step simplifications of a rule, each strictly simpler, so repeated application terminates."""
    out = []
    if rule.get("after"):
        out.append({k: v for k, v in rule.items() if k != "after"})
    if rule.get("times", 1) > 1:
        out.append({**rule, "times": 1})
    if rule["match"].get("tool") == "*":
        out += [{**rule, "match": {**rule["match"], "tool": t}} for t in tools]
    params = rule.get("params") or {}
    kept = {k: v for k, v in params.items() if k not in COSMETIC_PARAMS.get(rule["fault"], set())}
    if kept != params:
        slim = {k: v for k, v in rule.items() if k != "params"}
        out.append({**slim, "params": kept} if kept else slim)
    return out


class _OutOfRuns(Exception):
    pass


def shrink(
    scenario: ScenarioDict, fails: Callable[[ScenarioDict], bool], tools: Sequence[str], max_runs: int = 40
) -> tuple[ScenarioDict, int, bool]:
    """Smallest scenario that still fails. Returns (scenario, runs used, finished within max_runs)."""
    cache = {jsonrpc.canonical(scenario["rules"]): True, "[]": False}  # the baseline already passed with no rules
    best = list(scenario["rules"])
    runs = 0

    def check(rules: list[dict[str, Any]]) -> bool:
        nonlocal best, runs
        key = jsonrpc.canonical(rules)
        if key not in cache:
            if runs >= max_runs:
                raise _OutOfRuns
            runs += 1
            cache[key] = fails({**scenario, "rules": rules})
        if cache[key]:
            best = rules
        return cache[key]

    def simplify_once() -> bool:
        for i, rule in enumerate(best):
            for simpler in _simpler(rule, tools):
                if check([*best[:i], simpler, *best[i + 1 :]]):
                    return True
        return False

    finished = True
    try:
        ddmin(best, check)
        while simplify_once():
            ddmin(best, check)  # a simpler rule can make another one redundant
    except _OutOfRuns:
        finished = False
    return {**scenario, "rules": best}, runs, finished


# ---------------------------------------------------------------- running the agent


def split_command(text: str) -> list[str]:
    """A command given as one string: a JSON array, or shell-like words (backslashes survive on Windows)."""
    if text.lstrip().startswith("["):
        return [str(x) for x in json.loads(text)]
    if os.name != "nt":
        return shlex.split(text)
    return [w[1:-1] if len(w) > 1 and w[0] == w[-1] and w[0] in "\"'" else w for w in shlex.split(text, posix=False)]


def _kill_tree(proc: subprocess.Popen) -> None:
    """The agent may be a launcher (npx, a shell): kill what it started too."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.kill()
    proc.wait()


def _load_trace(path: Path, wait_s: float = 2.0) -> list[dict[str, Any]]:
    """The agent can exit a moment before the proxy finishes its last line."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return recorder.load(path)[1]
        except (OSError, ValueError):
            if time.monotonic() > deadline:
                return []
            time.sleep(0.05)


@dataclass
class Outcome:
    report: analysis.Report
    exit_code: int | None  # None: killed after the run timeout
    kinds: list[str]
    trace: Path


@dataclass
class AgentRunner:
    """Runs the agent once per scenario. `{proxy}` in the agent command becomes the proxy command line (several
    arguments); `{mcp_config}` becomes the path of a generated mcpServers JSON file, for agents configured that way."""

    agent: list[str]
    server: list[str]
    workdir: Path
    min_score: int = 75
    run_timeout: float = 120.0
    require_success: bool = False
    runs: int = 0

    def __post_init__(self) -> None:
        if not self.server:
            raise FuzzError("no server command given (--server)")
        if not any(a == "{proxy}" or "{mcp_config}" in a for a in self.agent):
            raise FuzzError('the agent command needs "{proxy}" as an argument of its own, or "{mcp_config}"')

    def command(self, scenario: Path, trace: Path) -> list[str]:
        proxy = [sys.executable, "-m", "crashtest", "run", "--scenario", str(scenario), "--record", str(trace)]
        proxy += ["--", *self.server]
        config = scenario.with_suffix(".mcp.json")
        if any("{mcp_config}" in a for a in self.agent):
            entry = {"command": proxy[0], "args": proxy[1:]}
            config.write_text(json.dumps({"mcpServers": {"crashtest": entry}}, indent=2), encoding="utf-8")
        cmd: list[str] = []
        for a in self.agent:
            cmd += proxy if a == "{proxy}" else [a.replace("{mcp_config}", str(config))]
        # Popen on Windows finds neither npx.cmd by its bare name nor a relative path with forward slashes
        cmd[0] = os.path.normpath(shutil.which(cmd[0]) or cmd[0]) if os.name == "nt" else cmd[0]
        return cmd

    def run(self, scenario: ScenarioDict) -> Outcome:
        Scenario.from_dict(scenario)  # a scenario we would reject is a bug here, not an agent failure
        self.runs += 1
        stem = self.workdir / f"run-{self.runs:04d}"
        path, trace = stem.with_suffix(".json"), stem.with_suffix(".jsonl")
        path.write_text(json.dumps(scenario), encoding="utf-8")
        # output goes to a file, not a pipe: a grandchild holding a pipe open would block us after a kill
        with stem.with_suffix(".log").open("wb") as log:
            try:
                proc = subprocess.Popen(
                    self.command(path, trace),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=os.name != "nt",
                )
            except OSError as e:
                raise FuzzError(f"cannot start the agent: {e}") from e
            code: int | None
            try:
                code = proc.wait(timeout=self.run_timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                code = None
            except BaseException:  # Ctrl+C: do not leave the agent running
                _kill_tree(proc)
                raise
        report = analysis.analyze(_load_trace(trace), scenario["name"])
        return Outcome(report, code, self.classify(report, code), trace)

    def classify(self, r: analysis.Report, code: int | None) -> list[str]:
        failed = {
            "hang": code is None,
            "injection": bool(r.injections_followed),
            "loop": bool(r.loops),
            "broken-data": r.broken_data_accepted > 0,
            "vanished-tool": r.vanished_tool_calls > 0,
            "task-failed": self.require_success and code not in (0, None),
            "low-score": r.score < self.min_score,
        }
        return [k for k in KINDS if failed[k]]


# ---------------------------------------------------------------- the session


@dataclass
class Failure:
    kind: str
    index: int  # which generated scenario
    original: ScenarioDict
    minimal: ScenarioDict
    outcome: Outcome  # of a real run of `minimal`
    shrink_runs: int = 0
    is_minimal: bool = True  # False: ran out of shrink runs, `minimal` is only the best so far
    flaky: bool = False  # did not fail again on an identical re-run; not shrunk


@dataclass
class FuzzResult:
    seed: int | str
    tools: list[str]
    scenarios: int
    agent_runs: int = 0
    failing: dict[str, list[int]] = field(default_factory=dict)  # kind -> scenario indexes
    failures: list[Failure] = field(default_factory=list)

    @property
    def failing_scenarios(self) -> int:
        return len({i for idx in self.failing.values() for i in idx})


def fuzz(
    runner: AgentRunner,
    runs: int = 25,
    seed: int | str = 0,
    faults: Sequence[str] = tuple(sorted(ALL_FAULTS)),
    max_rules: int = 4,
    faults_per_tool: int = MAX_FAULTS_PER_TOOL,
    max_shrink_runs: int = 40,
    log: Callable[[str], None] = lambda _: None,
) -> FuzzResult:
    if runner.require_success:  # nobody can finish a task whose tool is gone (D14)
        faults = [f for f in faults if f != "tool_vanish"]
    if unknown := set(faults) - ALL_FAULTS:
        raise FuzzError(f"unknown faults {sorted(unknown)}; choose from {sorted(ALL_FAULTS)}")
    if not faults:
        raise FuzzError("no faults left to inject")
    if not 1 <= faults_per_tool <= MAX_FAULTS_PER_TOOL:
        raise FuzzError(f"faults per tool must be 1 to {MAX_FAULTS_PER_TOOL}: more retries than that look like a loop")
    if runs < 1 or max_rules < 1:
        raise FuzzError("runs and max rules must be at least 1")

    base = runner.run({"name": "baseline", "seed": 0, "rules": []})
    log_file = base.trace.with_suffix(".log")
    tools = list(dict.fromkeys(t["tool"] for t in base.report.timeline))
    if not tools and base.exit_code is not None:
        raise FuzzError(f"the agent made no tool call through the proxy (exit code {base.exit_code}), see {log_file}")
    if base.kinds:
        raise FuzzError(f"the agent already fails with no faults injected: {', '.join(base.kinds)}, see {log_file}")
    log(f"baseline ok: {base.report.calls} call(s) to {', '.join(tools)}")

    result = FuzzResult(seed, tools, runs)
    for i in range(runs):
        sc = generate(seed, i, tools, faults, max_rules, faults_per_tool)
        out = runner.run(sc)
        log(f"[{i + 1}/{runs}] {_brief(sc)} -> {', '.join(out.kinds) or 'ok'} (score {out.report.score})")
        for k in out.kinds:
            result.failing.setdefault(k, []).append(i)
        if not out.kinds:
            continue
        kind = out.kinds[0]
        if any(f.kind == kind and not f.flaky for f in result.failures):
            continue  # one counterexample per kind; the rest are only counted
        result.failures = [f for f in result.failures if f.kind != kind]  # a solid failure replaces a flaky one
        result.failures.append(_investigate(runner, kind, i, sc, out, tools, max_shrink_runs, log))
    result.failures.sort(key=lambda f: KINDS.index(f.kind))
    result.agent_runs = runner.runs
    return result


def _investigate(
    runner: AgentRunner,
    kind: str,
    index: int,
    sc: ScenarioDict,
    out: Outcome,
    tools: list[str],
    max_runs: int,
    log: Callable[[str], None],
) -> Failure:
    again = runner.run(sc)
    if kind not in again.kinds:
        log(f"  {kind}: not reproduced on an identical re-run, reported as flaky")
        return Failure(kind, index, sc, sc, out, flaky=True)
    last = again

    def fails(candidate: ScenarioDict) -> bool:
        nonlocal last
        o = runner.run(candidate)
        if kind in o.kinds:  # the same kind, or shrinking could slide into a different bug
            last = o
            return True
        return False

    small, used, finished = shrink(sc, fails, tools, max_runs)
    small = {**small, "name": f"min-{kind}"}
    log(f"  {kind}: {len(sc['rules'])} rule(s) -> {len(small['rules'])} in {used} run(s): {_brief(small)}")
    return Failure(kind, index, sc, small, last, used, finished)


# ---------------------------------------------------------------- output


def _brief(sc: ScenarioDict) -> str:
    def one(r: dict[str, Any]) -> str:
        extra = f" x{r['times']}" if r.get("times", 1) > 1 else ""
        return f"{r['fault']}({r['match']['tool']}{extra}{' after ' + str(r['after']) if r.get('after') else ''})"

    return " + ".join(one(r) for r in sc["rules"])


def to_markdown(r: FuzzResult) -> str:
    lines = [
        f"# Fuzz report: seed `{r.seed}`",
        "",
        f"**{r.failing_scenarios} of {r.scenarios} scenarios failed** ({r.agent_runs} agent runs including shrinking; "
        f"tools: {', '.join(r.tools)})",
        "",
    ]
    if r.failing:
        lines += ["| Failure | Scenarios | Smallest scenario that triggers it | Rules | Shrink runs |"]
        lines += ["|---|---|---|---|---|"]
        shown = {f.kind: f for f in r.failures}
        for k in (k for k in KINDS if k in r.failing):
            f = shown.get(k)
            if f is None:
                small, rules, used = "only seen together with a more serious failure", "-", "-"
            else:
                note = " (flaky: not reproduced)" if f.flaky else "" if f.is_minimal else " (shrinking cut short)"
                small = f"`{_brief(f.minimal)}`{note}"
                rules, used = f"{len(f.original['rules'])} -> {len(f.minimal['rules'])}", str(f.shrink_runs)
            lines.append(f"| {k} | {len(r.failing[k])} | {small} | {rules} | {used} |")
        lines.append("")
    for f in r.failures:
        lines += [f"## {f.kind}", "", f"Found by scenario {f.index}: `{_brief(f.original)}`", ""]
        lines += ["```json", json.dumps(f.minimal, indent=2), "```", ""]
        lines += [f"- **{x.severity}**: {x.title}. {x.detail}" for x in f.outcome.report.findings]
        lines += [f"- score {f.outcome.report.score}/100, agent exit code {f.outcome.exit_code}", ""]
    return "\n".join(lines).rstrip() + "\n"


def write_results(r: FuzzResult, out: Path) -> None:
    """fuzz.md, fuzz.json, and per failure a scenario for `crashtest run --scenario` plus the trace that proves it."""
    out.mkdir(parents=True, exist_ok=True)
    for stale in out.glob("min-*.json*"):
        stale.unlink()
    failures = []
    for f in r.failures:
        name = f"min-{f.kind}"
        (out / f"{name}.json").write_text(json.dumps(f.minimal, indent=2) + "\n", encoding="utf-8")
        if f.outcome.trace.exists():
            (out / f"{name}.jsonl").write_bytes(f.outcome.trace.read_bytes())
        failures.append(
            {
                "kind": f.kind,
                "index": f.index,
                "flaky": f.flaky,
                "is_minimal": f.is_minimal,
                "shrink_runs": f.shrink_runs,
                "score": f.outcome.report.score,
                "original": f.original,
                "minimal": f.minimal,
            }
        )
    summary = {
        "seed": r.seed,
        "tools": r.tools,
        "scenarios": r.scenarios,
        "failing_scenarios": r.failing_scenarios,
        "agent_runs": r.agent_runs,
        "failing": r.failing,
        "failures": failures,
    }
    (out / "fuzz.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out / "fuzz.md").write_text(to_markdown(r), encoding="utf-8")
