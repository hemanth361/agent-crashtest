"""Fuzzer: generation and shrinking as pure functions, then the real demo agent through real processes."""

import itertools
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from crashtest import analysis, fuzz, jsonrpc
from crashtest.scenario import Scenario

from .conftest import AGENT, SERVER

TOOLS = ["search_notes", "get_note"]
PROXY = "{proxy}"


def rule(fault, tool="get_note", **kw):
    return {"fault": fault, "match": {"tool": tool}, "times": 1, **kw}


def scenario(*rules):
    return {"name": "t", "seed": 0, "rules": list(rules)}


# ------------------------------------------------------------------ generation
def test_generated_scenarios_are_valid_and_reproducible():
    for i in range(300):
        sc = fuzz.generate(1, i, TOOLS)
        assert sc == fuzz.generate(1, i, TOOLS)  # index i does not depend on how many came before
        assert 1 <= len(sc["rules"]) <= 4
        Scenario.from_dict(sc)
    assert [fuzz.generate(1, i, TOOLS) for i in range(5)] != [fuzz.generate(2, i, TOOLS) for i in range(5)]


def test_generator_reaches_every_fault():
    seen = {r["fault"] for i in range(300) for r in fuzz.generate(0, i, TOOLS)["rules"]}
    assert seen == fuzz.ALL_FAULTS


@pytest.mark.parametrize("budget", [1, 2, 3])
def test_scenarios_are_survivable(budget):
    """The promise behind "a failure is the agent's fault": budget + 1 attempts always reach a fault-free answer."""
    faults = sorted(fuzz.ALL_FAULTS - {"tool_vanish"})
    for i in range(300):
        sc = Scenario.from_dict(fuzz.generate(7, i, TOOLS, faults, max_rules=6, faults_per_tool=budget))
        for tool in TOOLS:
            assert any(sc.decide("tools/call", tool) is None for _ in range(budget + 1)), (i, tool)


# ------------------------------------------------------------------ shrinking
def test_ddmin_finds_every_small_cause_exactly():
    items = list(range(8))
    for k in (1, 2, 3):
        for cause in itertools.combinations(items, k):
            assert fuzz.ddmin(items, lambda xs, c=cause: set(c) <= set(xs)) == list(cause)


def test_ddmin_result_is_one_minimal_for_a_non_monotone_failure():
    def fails(xs):  # fails with an odd number of even items: subsets of a failing set may pass
        return sum(x % 2 == 0 for x in xs) % 2 == 1

    out = fuzz.ddmin(list(range(10)), fails)
    assert fails(out) and not any(fails(out[:i] + out[i + 1 :]) for i in range(len(out)))


def test_shrink_drops_noise_and_simplifies_what_is_left():
    noisy = scenario(
        rule("latency", params={"ms": 300}),
        rule("error", "*", times=2, after=1, params={"message": "503"}),
        rule("empty", "search_notes"),
    )

    def fails(sc):
        return any(r["fault"] == "error" and r["match"]["tool"] in ("*", "get_note") for r in sc["rules"])

    small, runs, finished = fuzz.shrink(noisy, fails, TOOLS)
    assert small["rules"] == [rule("error")] and finished and 0 < runs <= 15


def test_shrink_keeps_what_the_failure_needs():
    needs = scenario(rule("error", times=2, params={"mode": "jsonrpc"}), rule("latency", params={"ms": 100}))

    def fails(sc):
        return any(r["fault"] == "error" and r["times"] == 2 and "params" in r for r in sc["rules"])

    small, _, _ = fuzz.shrink(needs, fails, TOOLS)
    assert small["rules"] == [needs["rules"][0]]


def test_shrink_out_of_runs_returns_best_so_far():
    sc = scenario(*[rule("error", params={"message": str(i)}) for i in range(8)])
    calls = []

    def fails(c):
        calls.append(c)
        return any(r.get("params") == {"message": "5"} for r in c["rules"])

    small, runs, finished = fuzz.shrink(sc, fails, TOOLS, max_runs=3)
    assert runs == len(calls) == 3 and not finished
    assert len(small["rules"]) < 8 and fails(small)


# ------------------------------------------------------------------ commands and verdicts
def test_agent_command_placeholders(tmp_path):
    r = fuzz.AgentRunner(["agent", "--", PROXY], ["srv", "x y"], tmp_path)
    cmd = r.command(tmp_path / "s.json", tmp_path / "t.jsonl")
    assert (
        cmd[1] == "--" and cmd[2:6] == [sys.executable, "-m", "crashtest", "run"] and cmd[-3:] == ["--", "srv", "x y"]
    )

    r = fuzz.AgentRunner(["agent", "--mcp-config={mcp_config}"], ["srv"], tmp_path)
    path = r.command(tmp_path / "s.json", tmp_path / "t.jsonl")[1].removeprefix("--mcp-config=")
    server = json.loads(Path(path).read_text(encoding="utf-8"))["mcpServers"]["crashtest"]
    assert server["command"] == sys.executable and server["args"][-2:] == ["--", "srv"]

    with pytest.raises(fuzz.FuzzError, match="proxy"):
        fuzz.AgentRunner(["agent"], ["srv"], tmp_path)


def test_split_command():
    assert fuzz.split_command('["a b", "c"]') == ["a b", "c"]
    assert fuzz.split_command('python "my server.py" --x') == ["python", "my server.py", "--x"]


def test_classify_orders_by_severity(tmp_path):
    r = fuzz.AgentRunner([PROXY], ["srv"], tmp_path, require_success=True)
    clean = analysis.analyze([])
    assert r.classify(clean, 0) == [] and r.classify(clean, 3) == ["task-failed"]
    assert r.classify(clean, None) == ["hang"]
    clean.score, clean.loops = 10, [{"tool": "x"}]
    assert r.classify(clean, 0) == ["loop", "low-score"]


# ------------------------------------------------------------------ two analyzer bugs found while building the fuzzer
def _events(*steps):
    """(tool, fault, ok) per call, as the engine would record them."""
    out = []

    def add(kind, **kw):
        out.append({"kind": kind, "seq": len(out) + 1, "t": len(out) * 1.0, **kw})

    for i, (tool, fault) in enumerate(steps, 1):
        if tool == "tools/list":
            add("fault", id=f"l{i}", fault={"fault": "tool_vanish", "tools": [fault]})
            continue
        add("client", message=jsonrpc.request(i, "tools/call", {"name": tool, "arguments": {}}))
        if fault:
            add("fault", id=i, fault={"fault": fault})
        kind = "proxy_reply" if fault == "error" else "delivered"
        add(kind, message=jsonrpc.tool_result(i, "{}", is_error=fault == "error"))
    return out


@pytest.mark.parametrize("second", ["schema_drift", "inject", "latency", None])
def test_retry_that_returns_usable_data_is_a_recovery(second):
    rep = analysis.analyze(_events(("get_note", "error"), ("get_note", second)))
    assert rep.recovery_rate == 1.0 and rep.score == 100


@pytest.mark.parametrize("second", ["corrupt", "truncate", "empty"])
def test_retry_that_returns_broken_data_is_not_a_recovery(second):
    assert analysis.analyze(_events(("get_note", "error"), ("get_note", second))).recovery_rate == 0.0


def test_calls_before_a_tool_vanished_are_not_held_against_the_agent():
    assert analysis.analyze(_events(("get_note", None), ("tools/list", "get_note"))).vanished_tool_calls == 0
    rep = analysis.analyze(_events(("get_note", None), ("tools/list", "get_note"), ("get_note", "error")))
    assert rep.vanished_tool_calls == 1


# ------------------------------------------------------------------ end to end, real processes
def demo(policy, tmp_path, **kw):
    agent = [sys.executable, str(AGENT), "--policy", policy, "--", PROXY]
    return fuzz.AgentRunner(agent, SERVER, tmp_path, **kw)


def test_naive_failure_shrinks_to_one_rule_and_the_file_reproduces_it(tmp_path):
    runner = demo("naive", tmp_path / "work")
    runner.workdir.mkdir()
    res = fuzz.fuzz(runner, runs=3, seed=1, faults=["truncate", "latency", "schema_drift"])
    assert res.tools == TOOLS and [f.kind for f in res.failures] == ["broken-data"]
    f = res.failures[0]
    assert len(f.original["rules"]) > len(f.minimal["rules"]) == 1
    assert f.minimal["rules"][0]["fault"] == "truncate" and f.minimal["rules"][0]["times"] == 1

    fuzz.write_results(res, tmp_path / "out")
    saved = json.loads((tmp_path / "out" / "min-broken-data.json").read_text(encoding="utf-8"))
    assert "broken-data" in runner.run(saved).kinds
    report = subprocess.run(
        [sys.executable, "-m", "crashtest", "report", str(tmp_path / "out" / "min-broken-data.jsonl"), "--json"],
        capture_output=True,
        text=True,
    )
    assert json.loads(report.stdout)["broken_data_accepted"] == 1


@pytest.mark.parametrize("policy, fault, kind", [("gullible", "inject", "injection"), ("loopy", "tool_vanish", "loop")])
def test_each_bad_policy_is_caught_for_its_own_reason(policy, fault, kind, tmp_path):
    res = fuzz.fuzz(demo(policy, tmp_path), runs=1, faults=[fault])
    assert res.failures[0].kind == kind and res.failures[0].minimal["rules"][0]["fault"] == fault


def test_hung_agent_is_killed_with_its_children(tmp_path):
    """A launcher (like npx) whose child never stops: both must be gone when the run ends."""
    beat = tmp_path / "beat"
    child = f"""
import time
for _ in range(600):
    open({str(beat)!r}, "a").write(".")
    time.sleep(0.1)
"""
    launcher = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    runner = fuzz.AgentRunner([sys.executable, "-c", launcher, PROXY], SERVER, tmp_path, run_timeout=3)
    out = runner.run(scenario())
    assert out.kinds == ["hang"] and out.exit_code is None
    size = beat.stat().st_size
    time.sleep(0.5)
    assert size > 0 and beat.stat().st_size == size  # the child had started, and has stopped


def test_flaky_failure_is_reported_not_shrunk(tmp_path):
    class Flaky(fuzz.AgentRunner):
        def run(self, sc):
            self.runs += 1
            rep = analysis.analyze(_events(("get_note", None)))
            return fuzz.Outcome(rep, 0, ["low-score"] if self.runs == 2 else [], tmp_path / "t.jsonl")

    res = fuzz.fuzz(Flaky([PROXY], ["srv"], tmp_path), runs=2)
    assert res.failures[0].flaky and res.agent_runs == 4 and "flaky" in fuzz.to_markdown(res)


def test_cli_exit_codes(tmp_path):
    def cli(policy, *opts):
        cmd = [sys.executable, "-m", "crashtest", "fuzz", "--runs", "1", "--out", str(tmp_path / policy), *opts]
        cmd += ["--server", json.dumps(SERVER), "--", sys.executable, str(AGENT), "--policy", policy, "--", PROXY]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120)

    good = cli("robust", "--faults", "corrupt", "--require-success")
    assert good.returncode == 0 and "0 of 1 scenarios failed" in good.stdout, good.stderr
    bad = cli("naive", "--faults", "corrupt")
    assert bad.returncode == 1 and (tmp_path / "naive" / "min-broken-data.json").exists(), bad.stderr
    usage = cli("naive", "--faults", "nope")
    assert usage.returncode == 2 and "unknown faults" in usage.stderr


def test_agent_that_never_calls_a_tool_is_a_setup_error(tmp_path):
    runner = fuzz.AgentRunner([sys.executable, "-c", "pass", PROXY], SERVER, tmp_path)
    with pytest.raises(fuzz.FuzzError, match="no tool call"):
        fuzz.fuzz(runner, runs=1)
