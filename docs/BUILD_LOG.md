# Build log

Timestamped record of what was built, what ran, and what broke.

- 2026-12-28 23:08 Started. Surveyed existing "mcp chaos" repos: fault injection exists; none record/replay or score agent behaviour or trace injection propagation. Wrote PLAN.md and DECISIONS.md (D1-D9).
- 2026-12-28 23:12 Wrote core: jsonrpc, scenario (seeded rules), faults (10), engine, recorder, upstreams (subprocess + replay), stdio proxy, analyzer, client, CLI, example notes server, demo agent with 4 policies, 6 scenarios.
- 2026-12-28 23:15 First end-to-end run on Windows: robust agent 100/A, naive 75/B on flaky-network. Fixed: package export shadowed the analyze module (renamed to analysis.py); rule 'after' counts only calls that reach the rule (scenario fixed); latency not visible in timeline (delayed-but-unchanged replies now logged). Scoring change: retry and recovery scored separately (20 each) so bounded retries in a permanent outage beat giving up.
- 2026-12-28 23:24 Test suite: 60 tests (units + end-to-end matrix through real subprocesses), green locally on Windows / py3.10. Fixed during e2e: schema-drift rule never fired (after counts per rule); default drift appended _v2 to every key, which no agent could adapt to (now snake->camel by default, suffix opt-in).
- 2026-12-28 23:24 Results matrix (examples/matrix.py) exposed a scoring hole: naive agent scored 100 on bad-data while silently accepting a corrupt payload. Added "broken data accepted" (D11) and treated drifted re-reads as clean (D13). Matrix now ranks robust first on every scenario. Decisions D10-D13 recorded.
