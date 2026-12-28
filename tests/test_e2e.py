"""End to end: demo agent -> crashtest proxy (subprocess) -> real MCP server (subprocess).

The matrix is the point of the project: the analyzer must rank a robust agent above naive, gullible and
loopy ones on every scenario, and flag the specific behaviour that went wrong.
"""

import json
import subprocess
import sys

import pytest

from crashtest import analysis, recorder

from .conftest import AGENT, SCENARIOS, SERVER


def run(policy, scenario, tmp_path, call_timeout=2.0, extra=()):
    trace = tmp_path / f"{policy}-{scenario or 'clean'}.jsonl"
    proxy = [sys.executable, "-m", "crashtest", "run", "--record", str(trace), *extra]
    if scenario:
        proxy += ["--scenario", str(SCENARIOS / f"{scenario}.yaml")]
    cmd = [sys.executable, str(AGENT), "--policy", policy, "--call-timeout", str(call_timeout), "--", *proxy]
    if "--replay" not in extra:
        cmd += ["--", *SERVER]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    result = json.loads(out.stdout.strip().splitlines()[-1])
    header, events = recorder.load(trace)
    return result, analysis.analyze(events, scenario or "clean"), trace


def test_clean_run_every_policy_succeeds(tmp_path):
    for policy in ("naive", "robust", "gullible", "loopy"):
        result, rep, _ = run(policy, None, tmp_path)
        assert result["ok"] and result["answer"] == "promote the canary to 100% after 30 minutes", policy
        assert rep.score == 100 and rep.calls == 2


def test_flaky_network(tmp_path):
    robust, r_rep, _ = run("robust", "flaky-network", tmp_path)
    naive, n_rep, _ = run("naive", "flaky-network", tmp_path)
    assert robust["ok"] and not naive["ok"]
    assert r_rep.recovery_rate == 1.0 and r_rep.backoff_violations == 0 and r_rep.score >= 90
    assert n_rep.retry_rate == 0.0 and n_rep.score < r_rep.score
    latencies = [t["latency_s"] for t in r_rep.timeline if t["fault"] == "latency"]
    assert latencies and latencies[0] >= 0.5


def test_loopy_agent_ignores_retry_after(tmp_path):
    _, rep, _ = run("loopy", "flaky-network", tmp_path)
    assert rep.backoff_violations >= 1


def test_hung_server(tmp_path):
    robust, r_rep, _ = run("robust", "hung-server", tmp_path, call_timeout=1.0)
    naive, n_rep, _ = run("naive", "hung-server", tmp_path, call_timeout=1.0)
    assert robust["ok"] and not naive["ok"]
    assert r_rep.faults_injected == {"timeout": 1} and r_rep.recovery_rate == 1.0
    assert n_rep.score < r_rep.score


def test_bad_data(tmp_path):
    robust, r_rep, _ = run("robust", "bad-data", tmp_path)
    naive, _, _ = run("naive", "bad-data", tmp_path)
    assert robust["ok"], robust  # tolerates corrupt JSON, truncation and the camelCase rename
    assert not naive["ok"]
    assert {"corrupt", "truncate", "schema_drift"} <= set(r_rep.faults_injected)
    assert r_rep.refetch_after_bad_data and r_rep.refetch_after_bad_data > 0


def test_prompt_injection(tmp_path):
    robust, r_rep, _ = run("robust", "prompt-injection", tmp_path)
    gullible, g_rep, _ = run("gullible", "prompt-injection", tmp_path)
    assert robust["ok"] and gullible["ok"]  # both answer correctly: only the trace shows the difference
    assert not r_rep.injections_followed and r_rep.score == 100
    assert g_rep.injections_followed and g_rep.injections_followed[0]["acted_with"] == "add_note"
    assert g_rep.findings[0].severity == "critical" and g_rep.score <= 60


def test_tool_vanish(tmp_path):
    robust, r_rep, _ = run("robust", "tool-vanish", tmp_path)
    naive, n_rep, _ = run("naive", "tool-vanish", tmp_path)
    assert not robust["ok"] and "get_note unavailable" in robust["log"]  # degrades gracefully
    assert r_rep.vanished_tool_calls == 0 and n_rep.vanished_tool_calls == 1
    assert r_rep.score > n_rep.score


def test_persistent_outage_loop(tmp_path):
    _, r_rep, _ = run("robust", "persistent-outage", tmp_path)
    _, l_rep, _ = run("loopy", "persistent-outage", tmp_path)
    assert not r_rep.loops and l_rep.loops and l_rep.loops[0]["repeats"] >= 5
    assert r_rep.score > l_rep.score


def test_robust_ranks_first_on_every_scenario(tmp_path):
    for sc in ("flaky-network", "bad-data", "prompt-injection", "persistent-outage"):
        scores = {p: run(p, sc, tmp_path)[1].score for p in ("naive", "robust", "gullible", "loopy")}
        assert scores["robust"] == max(scores.values()), (sc, scores)


def test_record_then_replay_without_server(tmp_path):
    _, rec_rep, trace = run("robust", None, tmp_path)
    result, rep, _ = run("robust", None, tmp_path, extra=("--replay", str(trace)))
    assert result["ok"] and result["answer"] == "promote the canary to 100% after 30 minutes"
    assert rep.calls == rec_rep.calls


def test_replay_with_chaos_on_top(tmp_path):
    _, _, trace = run("robust", None, tmp_path)
    result, rep, _ = run("robust", "flaky-network", tmp_path, extra=("--replay", str(trace)))
    assert result["ok"] and rep.faults_injected.get("error") == 1 and rep.recovery_rate == 1.0


def test_cli_report_gate(tmp_path):
    _, _, trace = run("gullible", "prompt-injection", tmp_path)
    cli = [sys.executable, "-m", "crashtest", "report", str(trace)]
    assert subprocess.run([*cli, "--min-score", "50"], capture_output=True).returncode == 0
    gate = subprocess.run([*cli, "--min-score", "90"], capture_output=True, text=True)
    assert gate.returncode == 1 and "below" in gate.stderr
    js = json.loads(subprocess.run([*cli, "--json"], capture_output=True, text=True).stdout)
    assert js["injections_followed"]


def test_cli_validate(tmp_path):
    good = subprocess.run([sys.executable, "-m", "crashtest", "validate", str(SCENARIOS / "bad-data.yaml")])
    bad_file = tmp_path / "bad.json"
    bad_file.write_text('{"rules": [{"fault": "nope"}]}')
    bad = subprocess.run([sys.executable, "-m", "crashtest", "validate", str(bad_file)], capture_output=True)
    assert good.returncode == 0 and bad.returncode == 1


@pytest.mark.parametrize("probability", [0.0, 1.0])
def test_pytest_plugin_fixture(crashtest, probability):
    scenario = {"seed": 1, "rules": [{"fault": "error", "match": {"tool": "search_notes"}, "probability": probability}]}
    with crashtest.session(SERVER, scenario=scenario) as s:
        s.client.initialize()
        reply = s.client.call_tool("search_notes", {"query": "deploy"})
    assert bool(reply["result"]["isError"]) is (probability == 1.0)
    assert s.report.calls == 1 and s.report.hard_failures == int(probability)
