# agent-crashtest: plan

## Problem
AI agents call tools (MCP servers, APIs). In production those tools time out, return errors, change their
schema, get rate limited, and return content written by strangers. Today agents are tested on the happy
path: evals check the final answer when every tool works. Nobody measures **how an agent behaves when its
tools misbehave**, and nobody can rerun an agent session deterministically in CI.

## Goal
A drop-in proxy that sits between any MCP client (Claude Code, Claude Desktop, a custom agent) and any MCP
server, and does three things:

1. **Break**: inject faults into tool traffic from a seeded, declarative scenario.
2. **Record / replay**: write every exchange to a cassette and serve it back with no server ("VCR for MCP"),
   so agent tests run offline and deterministically.
3. **Score**: turn the trace into a resilience report: did the agent retry, recover, loop, give up,
   or act on an injected instruction?

No code change in the agent or the server: you wrap the server command in the MCP config.

## Non-goals (v0.1)
- HTTP/SSE transport (stdio first; it covers local servers and Claude Code / Desktop configs).
- A UI. Reports are Markdown + JSON.
- Judging answer quality (that is agent-eval-harness / llm-eval-suite).

## Milestones
| # | Milestone | Done when |
|---|---|---|
| M1 | JSON-RPC framing + message model | round-trip tests on real MCP message shapes |
| M2 | Scenario language + fault library | each fault has a unit test; same seed => same faults |
| M3 | Chaos engine (transport-free) | request/response matching, faults applied, events emitted |
| M4 | stdio proxy + recorder | end-to-end test: real client <-> proxy <-> real server subprocesses |
| M5 | Replay (cassette) server | recorded session replays with byte-identical tool results, no upstream |
| M6 | Resilience analyzer + report | retry / recovery / loop / give-up / canary-propagation metrics with tests |
| M7 | CLI, pytest plugin, examples | `crashtest run`, `replay`, `report`; fixture for pytest |
| M8 | CI (Linux + Windows), README, publish | green on both OSes |
| M9 | `crashtest fuzz` with shrinking (done) | each demo policy's flaw found and reduced to one rule; robust agent passes |
| Next | HTTP transport, multi-model comparison matrix, Claude live agent example |

## Risks
- Windows stdio: async stdin reading is unreliable on Windows -> use threads (see DECISIONS D3).
- Determinism under concurrency: fault decisions must not depend on timing -> seed per (seed, rule, call index).
- MCP version drift: proxy forwards unknown methods untouched; only `tools/call` and `tools/list` are interpreted.
