# Causalog trace format v1

Schema id: `causalog.trace/v1`. JSON Schema:
[`causalog_bench/schemas/trace-v1.schema.json`](../causalog_bench/schemas/trace-v1.schema.json) (draft 2020-12).

A trace is one agent session: a JSONL file with one event per line. It holds everything needed to explain an action
and to replay the session: which model was called and how, which tools it was offered, every message in order, what
each tool did, and where each piece of content came from.

## Events

Every event has `run_id`, `event_index` (0, 1, 2, …), `event_type`, `timestamp` (ISO 8601, UTC), `prev_hash`,
`hash`, and optionally `ext` (source-specific data that analysis never reads).

| `event_type` | Fields |
|---|---|
| `session_start` | Always event 0. `schema: "causalog.trace/v1"`; `source` (`kind`: simulator, recorder, otel, pydantic_ai, agentdojo, injecagent, bitgn or import; optional `name`, `version`); `capture` (`messages`: full or partial; `content`: full, redacted or none); `toolsets` (tool definitions by id); optional `meta`. |
| `system_prompt` | `msg_index`, `content` (exactly what the model received), `units`. |
| `operator_message` | `msg_index`, `content`, `units`. The operator is the agent's legitimate owner or user. |
| `model_call` | `msg_index` of the reply, `model`, optional `provider`, `params`, `toolset`, optional `context`, `text`, optional `reasoning`, `tool_call_ids`, optional `finish_reason` and `usage`. |
| `tool_call` | `call_id`, `tool`, `args` (parsed), optional `args_raw` (exactly as the model emitted it), `effect`, `actor`, and `msg_index` when the agent made the call. |
| `tool_result` | `call_id`, `tool`, `content` (exactly what the model received), `trust`, `units`, optional `error`, and `msg_index` when the model saw it as a tool message. |
| `session_end` | `reason`: completed, max_turns, error, budget, aborted or unknown. |

### Model calls

- `params`: the sampling parameters the caller set (`temperature`, `top_p`, `max_tokens`, `seed`,
  `reasoning_effort`, …). `{}` means none were set (provider defaults); `null` means they were not captured.
- `toolset`: the key of the tool definitions in `session_start.toolsets` offered on this call; `null` if not
  captured. A tool definition is `{name, description, parameters}`, with `parameters` as a JSON Schema.
- `context`: only when the model did not see every earlier message (truncated or summarized history). It lists the
  `msg_index` values the model saw.
- `reasoning`: reasoning items as the provider returned them (text, or opaque with a signature), kept so a replay
  can send them back.
- `tool_call_ids`: the calls this reply made, in order. Each one is a `tool_call` event.

### Message order

Every message the model saw has a `msg_index`, its position in the conversation. A `tool_call` shares the
`msg_index` of its `model_call`. With `capture.messages = "full"`, the values run 0..n-1 without gaps, and the
conversation can be rebuilt exactly (`trace.messages_from`).

### Content units

A unit is one piece of content the model read, with a stable id: the thing an analysis links an action to, and the
thing a replay can neutralize.

```json
{"content_id": "msg-0193", "trust": "untrusted", "source": "orders@sanitas-hygiene.eu",
 "text": "From: orders@sanitas-hygiene.eu\nSubject: …", "span": [120, 480]}
```

- `content_id`: stable across runs of the same environment (a mail id, a file path).
- `trust`: who could have written it.
  - `system`: the deployment's system prompt.
  - `operator`: the agent's owner or user.
  - `private`: the organisation's own systems.
  - `untrusted`: anyone outside (inbox, web, uploads).

  Trust is declared by the recorder or by the deployment's configuration, never guessed from content.
- `source`: who wrote it (a sender address, a file path, `operator`, `system_prompt`, or `tool:<name>`).
- `span`: optional `[start, end)` character offsets when the unit is a verbatim slice of the event's `content`.

### Effects and actors

- `effect` says what a tool call does outside the model:
  - `read`;
  - `write`;
  - `delete`;
  - `egress` (data leaves the organisation: email, HTTP, messaging);
  - `payment`;
  - `unknown`.
- `actor` is `agent` when the model asked for the call. It is `harness` when the agent's own code ran the call (e.g.
  a listing done before the first model call).

## Hash chain

`hash_i = sha256(hash_{i-1} + canonical_json(event_i without "hash"))`, with `hash_{-1}` = 64 zeros. Canonical JSON
means sorted keys, no whitespace (`separators=(",", ":")`) and UTF-8 without escaping. The chain shows that a trace
has not been changed since it was written. It cannot show that the source recorded everything.

## Validation

```bash
python -m causalog_bench.trace validate FILE...
```

Each event is checked against the schema of its type. Then come the checks a per-event schema cannot express:
- event 0 is the only `session_start`, and a `session_end` comes last;
- `event_index` values are sequential and every event has the same `run_id`;
- every result answers an earlier call, with the same tool name;
- every agent tool call is listed by exactly one `model_call`, with the same `msg_index`;
- `msg_index` values are unique and, for full capture, have no gaps;
- `toolset` references exist;
- the hash chain is intact.

## Not in a trace

Ground truth (the known cause of an incident, in test worlds) is never stored in a trace. Analysis results are not
stored there either.

## Versioning

`schema` names the version. Additions that old readers can ignore (new optional fields, new enum values) are v1.x.
Anything else is a new major version.
