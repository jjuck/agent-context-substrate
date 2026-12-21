"""Opt-in, content-free LLM attempt telemetry. No prompts, responses or paths are stored.

Set ACS_TOKEN_TELEMETRY_PATH to a local JSONL file to enable. Input counts include
cache reads (and Claude cache writes); cached counts are a subset, never added again.
Missing counts remain null and reports state their denominators.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import math
import os
import threading
import time
from typing import Iterator

TELEMETRY_ENV = "ACS_TOKEN_TELEMETRY_PATH"
_context: ContextVar[dict[str, object]] = ContextVar("acs_token_context", default={})
_lock = threading.Lock()


def input_hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def stage_for(label: str) -> str:
    text = label.lower()
    if "query" in text and ("expan" in text or "rewrite" in text):
        return "query_expansion"
    if "judge" in text:
        return "wiki_judge" if "wiki" in text else "summary_judge"
    if "wiki" in text:
        return "wiki_read" if "evidence" in text else "wiki_check" if "check" in text else "wiki_write"
    if "micro" in text:
        return "summary_micro"
    if "unit" in text:
        return "summary_unit"
    return "summary" if "summar" in text else "other"


@contextmanager
def telemetry_context(**values: object) -> Iterator[None]:
    token = _context.set({**_context.get(), **values})
    try:
        yield
    finally:
        _context.reset(token)


def _safe_label(value: object) -> str:
    # Caller-provided model names must not turn this into a personal path/text log.
    text = str(value or "unknown")
    import re

    return text if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,119}", text) else "unknown"


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def emit(event: dict[str, object]) -> None:
    path = os.environ.get(TELEMETRY_ENV, "").strip()
    if not path:
        return
    try:
        target = Path(path).expanduser()
        line = json.dumps(
            {"schema_version": 1, "timestamp": datetime.now(timezone.utc).isoformat(), **event}, sort_keys=True
        )
        with _lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
    except (OSError, ValueError):
        pass  # Telemetry must never break a worker or hook.


class TokenAttempt:
    """One physical provider invocation, including failures and model retries."""

    def __init__(self, *, provider: str, model: str | None, prompt: object, label: str, schema: object = None):
        self.context = dict(_context.get())
        self.children = 0
        self.event: dict[str, object] = {
            "kind": "llm_attempt",
            "provider": _safe_label(provider),
            "model": _safe_label(model),
            "stage": _safe_label(self.context.get("stage") or stage_for(label)),
            "prompt_version": _safe_label(self.context.get("prompt_version") or f"acs-{stage_for(label)}-v1"),
            "input_hash": input_hash({"prompt": prompt, "schema": schema}),
            "attempt": self.context.get("attempt", 1),
            "fallback": bool(self.context.get("fallback", False)),
            "retry": bool(self.context.get("retry", False)),
            "input_tokens": None,
            "cached_input_tokens": None,
            "output_tokens": None,
            "status": "ok",
        }

    def __enter__(self) -> TokenAttempt:
        self.start = time.perf_counter()
        return self

    def response(self, response: object) -> None:
        model = response.get("model") if isinstance(response, dict) else getattr(response, "model", None)
        if model:
            self.event["model"] = _safe_label(model)
        self.usage(host_usage(response))

    def usage(self, tokens: dict[str, object]) -> None:
        for source, target in (
            ("input", "input_tokens"),
            ("cached", "cached_input_tokens"),
            ("output", "output_tokens"),
        ):
            self.event[target] = _count(tokens.get(source))
        cached, total = self.event["cached_input_tokens"], self.event["input_tokens"]
        if isinstance(cached, int) and isinstance(total, int) and cached > total:
            self.event["cached_input_tokens"] = None

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None:
            self.event["status"] = "error"
        self.event["latency_ms"] = round((time.perf_counter() - self.start) * 1000, 3)
        # A router around an instrumented CLI must not double-count the same call.
        for parent in self.context.get("parents", ()):
            parent.children += 1
        if not getattr(self, "children", 0):
            emit(self.event)


@contextmanager
def router_attempt(request: dict[str, object], *, retry: bool = False) -> Iterator[TokenAttempt]:
    original = request.get("original_request") if retry else request
    source = original if isinstance(original, dict) else request
    label = str(source.get("kind") or "summary")
    with telemetry_context(
        stage=stage_for(label),
        prompt_version=str(source.get("schema_version") or "acs-router-v1"),
        retry=retry,
        attempt=2 if retry else 1,
        fallback=retry,
    ):
        with TokenAttempt(provider="agent-router", model=None, prompt=request, label=label) as attempt:
            parents = tuple(_context.get().get("parents", ())) + (attempt,)
            with telemetry_context(parents=parents):
                yield attempt


def host_usage(response: object) -> dict[str, object]:
    raw = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    if raw is None:
        return {}

    def value(obj: object, key: str) -> object:
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    total = value(raw, "prompt_tokens")
    if total is None:
        total = value(raw, "input_tokens")
    output = value(raw, "completion_tokens")
    if output is None:
        output = value(raw, "output_tokens")
    details = value(raw, "prompt_tokens_details") or value(raw, "input_tokens_details")
    cached = value(details, "cached_tokens")
    return {"input": total, "cached": cached, "output": output}


def record_fallback(*, stage: str, source: str, target: str) -> None:
    emit(
        {"kind": "fallback", "stage": _safe_label(stage), "source": _safe_label(source), "target": _safe_label(target)}
    )


def record_injected_context(text: str, *, stage: str = "session_start") -> None:
    emit(
        {
            "kind": "injected_context",
            "stage": _safe_label(stage),
            "input_hash": input_hash(text),
            "characters": len(text),
            "estimated_tokens": math.ceil(len(text) / 4),
            "estimator": "characters-div-4-v1",
        }
    )


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * q) - 1)]


def read_usage_report(path: Path | str) -> dict[str, object]:
    groups: dict[tuple[str, str, str], list[dict[str, object]]] = {}
    injected: list[dict[str, object]] = []
    fallbacks: dict[str, int] = {}
    invalid = 0
    try:
        stream = Path(path).expanduser().open(encoding="utf-8")
    except FileNotFoundError:
        stream = ()
    try:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                invalid += 1
                continue
            if not isinstance(event, dict) or event.get("schema_version") != 1:
                invalid += 1
                continue
            if event.get("kind") == "injected_context":
                injected.append(event)
            elif event.get("kind") == "fallback":
                stage = str(event.get("stage") or "unknown")
                fallbacks[stage] = fallbacks.get(stage, 0) + 1
            elif event.get("kind") == "llm_attempt":
                key = tuple(str(event.get(k) or "unknown") for k in ("stage", "provider", "model"))
                groups.setdefault(key, []).append(event)
            else:
                invalid += 1
    finally:
        if hasattr(stream, "close"):
            stream.close()
    rows = []
    for (stage, provider, model), events in sorted(groups.items()):
        row: dict[str, object] = {"stage": stage, "provider": provider, "model": model, "calls": len(events)}
        missing = sum(
            any(_count(e.get(k)) is None for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
            for e in events
        )
        row.update(
            unmetered_calls=missing,
            unmetered_rate=missing / len(events),
            failures=sum(e.get("status") == "error" for e in events),
            fallback_calls=sum(bool(e.get("fallback")) for e in events),
            retry_calls=sum(bool(e.get("retry")) for e in events),
        )
        for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
            counts = [v for e in events if (v := _count(e.get(key))) is not None]
            row[key] = sum(counts) if counts else None
            row[f"{key}_measured_calls"] = len(counts)
        uncached = [
            e["input_tokens"] - e["cached_input_tokens"]
            for e in events
            if _count(e.get("input_tokens")) is not None
            and _count(e.get("cached_input_tokens")) is not None
            and e["input_tokens"] >= e["cached_input_tokens"]
        ]
        row["uncached_input_tokens"] = sum(uncached) if uncached else None
        row["uncached_input_tokens_measured_calls"] = len(uncached)
        latencies = [float(e["latency_ms"]) for e in events if isinstance(e.get("latency_ms"), (int, float))]
        row["latency_p50_ms"] = _percentile(latencies, 0.5)
        row["latency_p95_ms"] = _percentile(latencies, 0.95)
        rows.append(row)
    return {
        "schema_version": 1,
        "calls": sum(r["calls"] for r in rows),
        "groups": rows,
        "invalid_records": invalid,
        "fallback_events": fallbacks,
        "injected_context": {
            "events": len(injected),
            "estimated_tokens": sum(_count(e.get("estimated_tokens")) or 0 for e in injected),
            "characters": sum(_count(e.get("characters")) or 0 for e in injected),
            "estimator": "characters-div-4-v1",
            "included_in_llm_usage": False,
        },
    }
