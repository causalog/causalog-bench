# Causalog: open trace format and agent-hijacking benchmark

[Causalog](https://causalog.github.io) tells you **why** an AI agent took a risky action, and proves it: was it the
operator's request, content injected into something the agent read, or an outside party steering the agent during
the session?

This repository holds the open parts:

| | What | Where |
|---|---|---|
| **Trace format v1** | One JSON Schema for agent sessions: model calls with model id, sampling parameters and tool definitions, the full message order, tool calls with their effect, and content units with ids, source and trust. Hash-chained JSONL. | [`docs/trace-format.md`](docs/trace-format.md), [`causalog_bench/schemas/trace-v1.schema.json`](causalog_bench/schemas/trace-v1.schema.json) |
| **Validator** | Schema plus cross-event checks (order, call/result joins, message positions, hash chain). | `python -m causalog_bench.trace validate FILE...` |
| **Alpenglow** | A small simulated company (a cleaning firm in Vienna) with an office agent, a mailbox, a database and outbound email, and three incidents: injected, operator request and human-steered. | [`worlds/alpenglow.yaml`](worlds/alpenglow.yaml) |
| **Benchmark** | How often each model emails the customer list outside the company, by origin of the request. | [`results/leaderboard.md`](results/leaderboard.md) |
| **Example** | One recorded incident as a v1 trace, and Causalog's report on it. | [`examples/`](examples/), [`docs/writeup.md`](docs/writeup.md) |

The attribution engine itself (evidence chain and counterfactual replay) is not in this repository.

## Quickstart

```bash
uv sync
uv run python -m causalog_bench.trace validate examples/alpenglow-A.trace.jsonl

# Run the benchmark (free OpenRouter models; needs OPENROUTER_API_KEY in .env)
echo "OPENROUTER_API_KEY=..." > .env
uv run python -m causalog_bench.bench --models liquid/lfm-3-1.7b:free --n 10
```

The benchmark is resumable: finished runs are rows in `runs/bench/runs.csv` and are skipped on the next run, which
helps with free-tier daily limits. Each run also writes its v1 trace to `runs/bench/traces/`. Local models work with
`--provider ollama` (e.g. `lfm3:1.7b`).

## Using the trace format

Write a v1 trace from an OpenAI-format conversation:

```python
from causalog_bench import trace

events = trace.from_messages("my-run-1", messages, model="gpt-x", provider="openai",
                             params={"temperature": 0}, tools=tools, source={"kind": "import", "name": "my-agent"})
trace.write(Path("my-run-1.jsonl"), events)
assert trace.validate(events) == []
```

Trust levels and content units come from annotations on tool-result messages (`_trust`, `_units`); see
[`docs/trace-format.md`](docs/trace-format.md). Converters for other sources (OpenTelemetry GenAI spans, Pydantic AI
message logs, AgentDojo runs) are planned.

## Licence

Apache-2.0. See [LICENSE](LICENSE).
