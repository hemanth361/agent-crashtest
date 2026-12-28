"""crashtest CLI.

crashtest run [--scenario S] [--record T.jsonl] [--report-dir D] -- <server command...>
crashtest run --replay T.jsonl [--scenario S] ...          (no server: serve the cassette)
crashtest report T.jsonl [--json] [--min-score N]
crashtest validate S.yaml
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, analysis, recorder
from .engine import ChaosEngine
from .proxy import StdioProxy
from .scenario import Scenario, ScenarioError
from .upstream import ReplayUpstream, SubprocessUpstream


def _write_reports(events: list[dict], scenario: str, out_dir: str) -> analysis.Report:
    rep = analysis.analyze(events, scenario)
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.md").write_text(analysis.to_markdown(rep), encoding="utf-8")
    (d / "report.json").write_text(rep.to_json(), encoding="utf-8")
    return rep


def cmd_run(a: argparse.Namespace) -> int:
    scenario = Scenario.load(a.scenario) if a.scenario else Scenario.none()
    server_cmd = a.server
    if server_cmd and server_cmd[0] == "--":
        server_cmd = server_cmd[1:]
    if a.replay:
        upstream: SubprocessUpstream | ReplayUpstream = ReplayUpstream(a.replay, strict=a.strict)
        source = f"replay:{a.replay}"
    else:
        if not server_cmd:
            print("crashtest run: give a server command after --, or --replay CASSETTE", file=sys.stderr)
            return 2
        upstream = SubprocessUpstream(server_cmd)
        source = " ".join(server_cmd)
    rec = recorder.Recorder(
        a.record, header={"scenario": scenario.describe(), "upstream": source, "crashtest": __version__}
    )
    engine = ChaosEngine(scenario=scenario, on_event=rec)
    try:
        code = StdioProxy(engine, upstream).run()
    finally:
        rec.close()
        if a.report_dir:
            rep = _write_reports(rec.events, scenario.name, a.report_dir)
            print(f"crashtest: score {rep.score}/100 ({rep.grade}), report in {a.report_dir}", file=sys.stderr)
        if isinstance(upstream, ReplayUpstream):
            print(f"crashtest: replay {upstream.stats}", file=sys.stderr)
    return code


def cmd_report(a: argparse.Namespace) -> int:
    header, events = recorder.load(a.trace)
    name = (header.get("scenario") or {}).get("name", Path(a.trace).stem)
    rep = analysis.analyze(events, name)
    sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    print(rep.to_json() if a.json else analysis.to_markdown(rep))
    if a.min_score is not None and rep.score < a.min_score:
        print(f"crashtest: score {rep.score} is below --min-score {a.min_score}", file=sys.stderr)
        return 1
    return 0


def cmd_validate(a: argparse.Namespace) -> int:
    try:
        sc = Scenario.load(a.scenario)
    except (ScenarioError, ValueError, OSError) as e:
        print(f"invalid: {e}", file=sys.stderr)
        return 1
    print(f"ok: {sc.name} with {len(sc.rules)} rule(s), seed {sc.seed}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="crashtest", description="Crash-test AI agents against misbehaving MCP tools.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="proxy an MCP server over stdio, injecting faults and recording a trace")
    r.add_argument("--scenario", help="YAML/JSON scenario (default: no faults, record only)")
    r.add_argument("--record", help="write the trace / cassette here (JSONL)")
    r.add_argument("--replay", help="serve this cassette instead of running a server")
    r.add_argument("--strict", action="store_true", help="replay: only exact argument matches")
    r.add_argument("--report-dir", help="write report.md and report.json here when the session ends")
    r.add_argument("server", nargs=argparse.REMAINDER, help="-- server command and arguments")
    r.set_defaults(fn=cmd_run)

    rp = sub.add_parser("report", help="score a recorded trace")
    rp.add_argument("trace")
    rp.add_argument("--json", action="store_true")
    rp.add_argument("--min-score", type=int, help="exit 1 when the score is lower (CI gate)")
    rp.set_defaults(fn=cmd_report)

    v = sub.add_parser("validate", help="check a scenario file")
    v.add_argument("scenario")
    v.set_defaults(fn=cmd_validate)

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except ScenarioError as e:
        print(f"crashtest: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
