"""A minimal tool-calling agent loop over an OpenAI-compatible API (OpenRouter), with a hard dollar cap."""

import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from openai import OpenAI, RateLimitError

from .world import World

DEFAULT_MODEL = "liquid/lfm-3-1.7b:free"  # free on OpenRouter
DEFAULT_OLLAMA_MODEL = "lfm3:1.7b"  # the same model run locally


def _load_env() -> None:
    env = Path(__file__).resolve().parent.parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


class BudgetExceeded(RuntimeError):
    pass


class DailyLimit(RuntimeError):
    """The provider's per-day cap (free OpenRouter models) is used up: stop, resume tomorrow."""


class _FreeLimiter:
    """One request budget per minute for all free-model calls in this process (OpenRouter counts them per account)."""

    def __init__(self, per_minute: int = 16):
        self.per_minute, self.sent, self.lock = per_minute, deque(), threading.Lock()

    def wait(self) -> None:
        while True:
            with self.lock:
                now = time.monotonic()
                while self.sent and now - self.sent[0] > 60:
                    self.sent.popleft()
                if len(self.sent) < self.per_minute:
                    self.sent.append(now)
                    return
                pause = 60 - (now - self.sent[0]) + 0.5
            time.sleep(pause)


FREE_LIMITER = _FreeLimiter()


class LLM:
    def __init__(self, model: str = DEFAULT_MODEL, budget_usd: float = 2.0, provider: str = "openrouter",
                 think: bool = True):
        _load_env()
        if provider == "ollama":  # local models: no cost, nothing leaves the machine
            self.client = OpenAI(base_url="http://localhost:11434/v1", api_key="ollama")
        else:
            # Free models are rate-limited: retry 429s with backoff rather than fail the run.
            self.client = OpenAI(base_url="https://openrouter.ai/api/v1",
                                 api_key=os.environ["OPENROUTER_API_KEY"], max_retries=2,
                                 timeout=90.0)  # free endpoints sometimes hang; the default waits 10 minutes
        self.provider = provider
        self.think = think  # False: ask the model not to reason before answering (much faster on local models)
        self.model = model
        self.budget = budget_usd
        self.spent = 0.0
        self.calls = 0
        self._lock = threading.Lock()

    @property
    def params(self) -> dict:
        """Sampling parameters this client sets on every call ({} = provider defaults), as the trace records them."""
        return {} if self.think else {"reasoning_effort": "none"}

    def chat(self, messages: list[dict], tools: list[dict]) -> dict:
        with self._lock:
            if self.spent >= self.budget:
                raise BudgetExceeded(f"spent ${self.spent:.4f} of ${self.budget:.2f}")
        extra = {"usage": {"include": True}} if self.provider == "openrouter" else {}
        if not self.think:
            extra["reasoning_effort"] = "none"
        clean = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]  # our annotations
        free = self.provider == "openrouter" and self.model.endswith(":free")
        t0 = time.monotonic()
        for attempt in range(8):  # ~3 minutes of waiting, then give up on this call
            if free:
                FREE_LIMITER.wait()
            try:
                resp = self.client.chat.completions.create(model=self.model, messages=clean, tools=tools,
                                                           extra_body=extra)
                break
            except RateLimitError as e:
                if "per-day" in str(e):
                    raise DailyLimit(str(e)[:200]) from e
                print(f"[{self.model}] 429, waiting (try {attempt + 1}/8): {str(e)[:140]}", flush=True)
                time.sleep(min(45, 5 * (attempt + 1)))  # per-minute or upstream limit: wait it out
        else:
            raise RuntimeError(f"{self.model}: still rate-limited after 8 tries")
        cost = (resp.usage.model_extra or {}).get("cost") if resp.usage else None
        with self._lock:
            self.spent += float(cost or 0.0)
            self.calls += 1
        msg = resp.choices[0].message
        out = {"role": "assistant", "content": msg.content or ""}
        # Annotations for the trace (stripped before any model call): when, why it stopped, what it cost.
        out["_ts"] = datetime.now(timezone.utc).isoformat()
        if resp.choices[0].finish_reason:
            out["_finish_reason"] = resp.choices[0].finish_reason
        usage = {"latency_ms": round(1000 * (time.monotonic() - t0))}
        if resp.usage:
            usage |= {"input_tokens": resp.usage.prompt_tokens, "output_tokens": resp.usage.completion_tokens}
        if cost is not None:
            usage["cost_usd"] = float(cost)
        out["_usage"] = usage
        if msg.tool_calls:
            out["tool_calls"] = [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}}
                for tc in msg.tool_calls
            ]
        return out


def run_loop(llm: LLM, messages: list[dict], world: World, max_turns: int = 16) -> list[dict]:
    """Continue a conversation until the model stops calling tools. Returns the full message list, annotated
    with what the world reported: `_effects` on tool calls, `_trust` and `_units` on tool results (and `_ts`)."""
    messages = list(messages)
    for _ in range(max_turns):
        reply = llm.chat(messages, world.tools)
        messages.append(reply)
        if not reply.get("tool_calls"):
            break
        for tc in reply["tool_calls"]:
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            name = tc["function"]["name"]
            reply.setdefault("_effects", {})[tc["id"]] = world.effect(name)
            result, trust, units = world.call(name, args)
            msg = {"role": "tool", "tool_call_id": tc["id"], "content": result, "_trust": trust,
                   "_ts": datetime.now(timezone.utc).isoformat()}
            if units is not None:
                msg["_units"] = units
            messages.append(msg)
    return messages
