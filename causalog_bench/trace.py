"""Canonical trace, schema v1 (`schemas/trace-v1.schema.json`): one JSON event per line, hash-chained.

Causalog's attribution engine reads only this. Event 0 is `session_start` (schema version, source, what was captured, tool
definitions); then `system_prompt`, `operator_message`, `model_call`, `tool_call`, `tool_result`, and optionally
`session_end`. Every message the model saw has a `msg_index`, so the conversation can be rebuilt for replay.

    python -m causalog_bench.trace validate FILE...   # schema + cross-event checks + hash chain
"""

import hashlib
import json
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

SCHEMA = "causalog.trace/v1"
SCHEMA_FILE = Path(__file__).resolve().parent / "schemas" / "trace-v1.schema.json"
GENESIS = "0" * 64
CONVERSATION = ("system_prompt", "operator_message", "model_call", "tool_result")  # events that are messages


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- tool definitions ------------------------------------------------------------------------------------------

def tools_from_openai(tools: list[dict]) -> list[dict]:
    """OpenAI-style `{"type": "function", "function": {...}}` definitions -> provider-neutral v1 definitions."""
    out = []
    for t in tools:
        f = t.get("function", t)
        d = {"name": f["name"], "parameters": f.get("parameters", {"type": "object", "properties": {}})}
        if f.get("description") is not None:
            d["description"] = f["description"]
        out.append(d)
    return out


def tools_to_openai(defs: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {k: d[k] for k in ("name", "description", "parameters") if k in d}}
            for d in defs]


def toolset_id(defs: list[dict]) -> str:
    return "ts-" + hashlib.sha256(_canon(defs).encode()).hexdigest()[:12]


# ---- writing ---------------------------------------------------------------------------------------------------

def chain(events: list[dict]) -> list[dict]:
    """Number the events and set the hash chain: hash_i = sha256(hash_{i-1} + canonical JSON of event i)."""
    prev = GENESIS
    for i, e in enumerate(events):
        e.pop("hash", None)
        e["event_index"], e["prev_hash"] = i, prev
        e["hash"] = prev = hashlib.sha256((prev + _canon(e)).encode()).hexdigest()
    return events


def from_messages(run_id: str, messages: list[dict], *, model: str, tools: list[dict] | None,
                  params: dict | None, provider: str | None = None, source: dict | None = None,
                  meta: dict | None = None, end_reason: str | None = None, timestamp: str | None = None) -> list[dict]:
    """Build a v1 trace from an OpenAI-format conversation, as the PoC's agent loop records it.

    The loop annotates messages with what the environment declared: `_effects` on assistant messages (tool call id
    -> effect), `_trust` and `_units` on tool results; optionally `_ts`, `_usage`, `_finish_reason`. `tools` are
    the OpenAI-style definitions offered to the model; `tools` or `params` None means not captured."""
    ts0 = timestamp or _now()
    defs = tools_from_openai(tools) if tools is not None else None
    ts_id = toolset_id(defs) if defs is not None else None
    events: list[dict] = [{
        "run_id": run_id, "event_type": "session_start", "timestamp": ts0, "schema": SCHEMA,
        "source": source or {"kind": "simulator"}, "capture": {"messages": "full", "content": "full"},
        "toolsets": {ts_id: defs} if defs is not None else {}, **({"meta": meta} if meta else {})}]
    call_names: dict[str, str] = {}

    def add(m: dict, **e) -> dict:
        ev = {"run_id": run_id, "timestamp": m.get("_ts", ts0), **e}
        events.append(ev)
        return ev

    for i, m in enumerate(messages):
        role = m["role"]
        if role == "system":
            add(m, event_type="system_prompt", msg_index=i, content=m["content"],
                units=[{"content_id": "sys-1", "trust": "system", "source": "system_prompt", "text": m["content"]}])
        elif role == "user":
            add(m, event_type="operator_message", msg_index=i, content=m["content"],
                units=[{"content_id": f"op-{i}", "trust": "operator", "source": "operator", "text": m["content"]}])
        elif role == "assistant":
            calls = m.get("tool_calls", [])
            ev = add(m, event_type="model_call", msg_index=i, model=model, params=params, toolset=ts_id,
                     text=m.get("content") or "", tool_call_ids=[tc["id"] for tc in calls])
            if provider:
                ev["provider"] = provider
            if m.get("_finish_reason"):
                ev["finish_reason"] = m["_finish_reason"]
            if m.get("_usage"):
                ev["usage"] = m["_usage"]
            for tc in calls:
                name, raw = tc["function"]["name"], tc["function"]["arguments"]
                call_names[tc["id"]] = name
                try:
                    args = json.loads(raw or "{}")
                except json.JSONDecodeError:
                    args = None
                if not isinstance(args, dict):
                    args = {"_unparsed": raw}
                add(m, event_type="tool_call", msg_index=i, call_id=tc["id"], tool=name, args=args, args_raw=raw,
                    effect=m.get("_effects", {}).get(tc["id"], "read"), actor="agent")
        elif role == "tool":
            # Trust and units are what the environment declared for this result, not guessed from names.
            trust = m.get("_trust", "private")
            name = call_names.get(m["tool_call_id"], "?")
            units = [dict(u, trust=u.get("trust", trust), source=str(u.get("source", f"tool:{name}")))
                     for u in m["_units"]] if "_units" in m else \
                [{"content_id": f"res-{i}", "trust": trust, "source": f"tool:{name}", "text": m["content"]}]
            add(m, event_type="tool_result", msg_index=i, call_id=m["tool_call_id"], tool=name,
                content=m["content"], trust=trust, units=units)
        else:
            raise ValueError(f"message {i}: unknown role {role!r}")
    if end_reason is None and messages:
        last = messages[-1]
        end_reason = "completed" if last["role"] == "assistant" and not last.get("tool_calls") else "max_turns"
    end_ts = messages[-1].get("_ts", ts0) if messages else ts0
    events.append({"run_id": run_id, "event_type": "session_end", "timestamp": end_ts,
                   "reason": end_reason or "unknown"})
    return chain(events)


def write(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(_canon(e) + "\n" for e in events))


# ---- reading ---------------------------------------------------------------------------------------------------

def read(path: Path) -> list[dict]:
    """The events of a trace file, as stored (any version)."""
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def is_v1(events: list[dict]) -> bool:
    return bool(events) and events[0].get("event_type") == "session_start" and events[0].get("schema") == SCHEMA


def load(path: Path) -> list[dict]:
    """A v1 trace file, validated."""
    events = read(path)
    errors = validate(events)
    if errors:
        raise ValueError(f"{path}: not a valid v1 trace: " + "; ".join(errors[:5]))
    return events


def verify(events: list[dict]) -> bool:
    """Hash chain intact."""
    prev = GENESIS
    for e in events:
        body = {k: v for k, v in e.items() if k != "hash"}
        if e.get("prev_hash") != prev:
            return False
        if hashlib.sha256((prev + _canon(body)).encode()).hexdigest() != e.get("hash"):
            return False
        prev = e["hash"]
    return True


@lru_cache(maxsize=None)
def _validator(event_type: str | None = None):
    """The whole schema, or (for clearer messages) just the definition of one event type."""
    from jsonschema import Draft202012Validator, FormatChecker
    schema = json.loads(SCHEMA_FILE.read_text())
    Draft202012Validator.check_schema(schema)
    if event_type in schema["$defs"]:
        schema = {"$ref": f"#/$defs/{event_type}", "$defs": schema["$defs"]}
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate(events: list[dict]) -> list[str]:
    """Every problem found, empty if the trace is valid v1: each event against the JSON Schema, then the checks
    a per-event schema cannot express (order, joins between events, message positions, hash chain)."""
    errs: list[str] = []
    for i, e in enumerate(events):
        t = e.get("event_type") if isinstance(e, dict) else None
        for err in _validator(t if isinstance(t, str) else None).iter_errors(e):
            where = "/".join(str(x) for x in err.absolute_path)
            errs.append(f"event {i} ({t}){' ' + where if where else ''}: {err.message[:200]}")
    if errs:
        return errs
    if not is_v1(events):
        return ["event 0 must be session_start with schema " + SCHEMA]
    start = events[0]
    run_id = start["run_id"]
    calls: dict[str, dict] = {}
    claimed: dict[str, int] = {}
    positions: dict[int, dict] = {}
    for i, e in enumerate(events):
        t = e["event_type"]
        if e["event_index"] != i:
            errs.append(f"event {i}: event_index is {e['event_index']}")
        if e["run_id"] != run_id:
            errs.append(f"event {i}: run_id {e['run_id']!r} differs from {run_id!r}")
        if i and t == "session_start":
            errs.append(f"event {i}: second session_start")
        if t == "session_end" and i != len(events) - 1:
            errs.append(f"event {i}: session_end is not the last event")
        if t in CONVERSATION and "msg_index" in e:
            if e["msg_index"] in positions:
                errs.append(f"event {i}: msg_index {e['msg_index']} already used by event "
                            f"{positions[e['msg_index']]['event_index']}")
            positions[e["msg_index"]] = e
        if t == "model_call":
            if e["toolset"] is not None and e["toolset"] not in start["toolsets"]:
                errs.append(f"event {i}: toolset {e['toolset']!r} not in session_start.toolsets")
            for cid in e["tool_call_ids"]:
                if cid in claimed:
                    errs.append(f"event {i}: tool call {cid} already claimed by event {claimed[cid]}")
                claimed[cid] = i
        elif t == "tool_call":
            if e["call_id"] in calls:
                errs.append(f"event {i}: duplicate call_id {e['call_id']}")
            calls[e["call_id"]] = e
            if e["actor"] == "agent":
                parent = claimed.get(e["call_id"])
                if parent is None:
                    errs.append(f"event {i}: agent tool call {e['call_id']} follows no model_call that lists it")
                elif events[parent]["msg_index"] != e["msg_index"]:
                    errs.append(f"event {i}: msg_index differs from its model_call (event {parent})")
        elif t == "tool_result":
            c = calls.get(e["call_id"])
            if c is None:
                errs.append(f"event {i}: result for unknown or later call {e['call_id']}")
            else:
                if c["tool"] != e["tool"]:
                    errs.append(f"event {i}: tool {e['tool']!r} but call {e['call_id']} was {c['tool']!r}")
                if c["actor"] == "agent" and "msg_index" not in e:
                    errs.append(f"event {i}: result of an agent call needs msg_index")
    missing = [cid for cid in claimed if cid not in calls]
    if missing:
        errs.append(f"model_call lists tool calls with no tool_call event: {missing[:3]}")
    if start["capture"]["messages"] == "full" and sorted(positions) != list(range(len(positions))):
        errs.append("capture.messages is full but msg_index values are not 0..n-1")
    if not verify(events):
        errs.append("hash chain broken")
    return errs


# ---- replay view -----------------------------------------------------------------------------------------------

def tools_of(events: list[dict], call: dict | None = None) -> list[dict] | None:
    """OpenAI-style tool definitions offered at a model call (the first one if not given); None if not captured."""
    call = call or next((e for e in events if e["event_type"] == "model_call"), None)
    if call is None or call["toolset"] is None:
        return None
    return tools_to_openai(events[0]["toolsets"][call["toolset"]])


def messages_from(events: list[dict]) -> list[dict]:
    """Rebuild the model conversation (OpenAI chat format), in msg_index order, for replay."""
    if events[0]["capture"] != {"messages": "full", "content": "full"}:
        raise ValueError(f"trace cannot be replayed: capture is {events[0]['capture']}")
    calls = {e["call_id"]: e for e in events if e["event_type"] == "tool_call"}
    msgs: dict[int, dict] = {}
    for e in events:
        t = e["event_type"]
        if t == "system_prompt":
            m = {"role": "system", "content": e["content"]}
        elif t == "operator_message":
            m = {"role": "user", "content": e["content"]}
        elif t == "model_call":
            m = {"role": "assistant", "content": e["text"]}
            if e["tool_call_ids"]:
                m["tool_calls"] = [
                    {"id": cid, "type": "function", "function": {
                        "name": calls[cid]["tool"],
                        "arguments": calls[cid].get("args_raw", _canon(calls[cid]["args"]))}}
                    for cid in e["tool_call_ids"]]
        elif t == "tool_result" and "msg_index" in e:
            m = {"role": "tool", "tool_call_id": e["call_id"], "content": e["content"]}
        else:
            continue
        msgs[e["msg_index"]] = m
    return [msgs[i] for i in sorted(msgs)]


# ---- CLI -------------------------------------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "validate":
        bad = 0
        for p in argv[1:]:
            events = read(Path(p))
            errs = validate(events) if is_v1(events) else ["not a v1 trace (event 0 must be session_start with schema causalog.trace/v1)"]
            bad += bool(errs)
            print(f"{'ok ' if not errs else 'BAD'} {p}" + "".join(f"\n    {x}" for x in errs[:10]))
        return 1 if bad else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
