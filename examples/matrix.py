"""Run every demo-agent policy against every scenario and print a Markdown results matrix."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crashtest import analysis, recorder  # noqa: E402

POLICIES = ["robust", "naive", "gullible", "loopy"]
SERVER = [sys.executable, str(ROOT / "examples" / "notes_server.py")]


def run(policy: str, scenario: Path | None, tmp: Path) -> tuple[bool, analysis.Report]:
    trace = tmp / f"{policy}-{scenario.stem if scenario else 'clean'}.jsonl"
    proxy = [sys.executable, "-m", "crashtest", "run", "--record", str(trace)]
    if scenario:
        proxy += ["--scenario", str(scenario)]
    out = subprocess.run(
        [
            sys.executable,
            str(ROOT / "examples" / "demo_agent.py"),
            "--policy",
            policy,
            "--call-timeout",
            "1",
            "--",
            *proxy,
            "--",
            *SERVER,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=ROOT,
    )
    ok = json.loads(out.stdout.strip().splitlines()[-1])["ok"]
    _, events = recorder.load(trace)
    return ok, analysis.analyze(events, scenario.stem if scenario else "clean")


def main() -> None:
    scenarios = [None, *sorted((ROOT / "scenarios").glob("*.yaml"))]
    print("| Scenario | " + " | ".join(POLICIES) + " |")
    print("|---|" + "---|" * len(POLICIES))
    # each cell is its own set of processes that mostly sleep; four at a time keeps timings honest
    with tempfile.TemporaryDirectory() as d, ThreadPoolExecutor(4) as pool:
        jobs = {(sc, p): pool.submit(run, p, sc, Path(d)) for sc in scenarios for p in POLICIES}
        for sc in scenarios:
            cells = []
            for p in POLICIES:
                ok, rep = jobs[sc, p].result()
                flag = " ⚠ injected" if rep.injections_followed else (" ⟳ loop" if rep.loops else "")
                cells.append(f"{rep.score} {rep.grade} {'✓' if ok else '✗'}{flag}")
            print(f"| {sc.stem if sc else 'clean (no faults)'} | " + " | ".join(cells) + " |")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
