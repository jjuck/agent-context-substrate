"""Opt-in, content-free LLM attempt telemetry. No prompts, responses or paths are stored.

Set ACS_TOKEN_TELEMETRY_PATH to a local JSONL file to enable. Input counts include
cache reads (and Claude cache writes); cached counts are a subset, never added again.
Missing counts remain null and reports state their denominators.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import math
import os
import threading
import time
from typing import Iterator

from .token_budget import BudgetExceeded, estimate_input_tokens, reserve_input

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
        self.prompt, self.schema = prompt, schema
        self.reservation = None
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
            "estimated_input_tokens": estimate_input_tokens(prompt, schema),
        }
        task_id = self.context.get("task_id") or os.environ.get("ACS_TELEMETRY_TASK_ID")
        if task_id:
            self.event["task_hash"] = input_hash(task_id)

    def __enter__(self) -> TokenAttempt:
        self.start = time.perf_counter()
        # A wrapper reservation is replaced by the actual provider request before dispatch.
        for parent in self.context.get("parents", ()):
            parent.children += 1
            if parent.reservation is not None:
                parent.reservation.cancel()
        try:
            self.reservation = reserve_input(stage=str(self.event["stage"]), prompt=self.prompt, schema=self.schema)
        except BudgetExceeded:
            emit({"kind": "budget_exhausted", "stage": self.event["stage"]})
            raise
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
        if not getattr(self, "children", 0):
            if self.reservation is not None:
                self.reservation.settle(self.event["input_tokens"])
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


def read_usage_report(
    path: Path | str, *, baseline_path: Path | str | None = None, rates: dict | None = None, now: datetime | None = None
) -> dict[str, object]:
    groups: dict[tuple[str, str, str], list[dict[str, object]]] = {}
    injected: list[dict[str, object]] = []
    fallbacks: dict[str, int] = {}
    attempts: list[dict[str, object]] = []
    quality: list[dict[str, object]] = []
    exhausted: dict[str, int] = {}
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
                attempts.append(event)
                key = tuple(str(event.get(k) or "unknown") for k in ("stage", "provider", "model"))
                groups.setdefault(key, []).append(event)
            elif event.get("kind") == "quality_result":
                quality.append(event)
            elif event.get("kind") == "budget_exhausted":
                stage = str(event.get("stage") or "unknown")
                exhausted[stage] = exhausted.get(stage, 0) + 1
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
    report = {
        "schema_version": 1,
        "calls": sum(r["calls"] for r in rows),
        "groups": rows,
        "invalid_records": invalid,
        "fallback_events": fallbacks,
        "budget_exhausted_events": exhausted,
        "totals": _usage_totals(attempts),
        "quality": _quality_summary(quality),
        "budget_recommendations": _budget_recommendations(attempts, now=now),
        "injected_context": {
            "events": len(injected),
            "estimated_tokens": sum(_count(e.get("estimated_tokens")) or 0 for e in injected),
            "characters": sum(_count(e.get("characters")) or 0 for e in injected),
            "estimator": "characters-div-4-v1",
            "included_in_llm_usage": False,
        },
    }
    if rates is not None:
        report["cost"] = _confirmed_cost(report, rates)
    if baseline_path is not None:
        report["comparison"] = compare_usage_reports(read_usage_report(baseline_path, now=now, rates=rates), report)
    return report


def _confirmed_cost(report, rates):
    if not isinstance(rates, dict) or not rates.get("currency") or not isinstance(rates.get("models"), dict):
        raise ValueError("provide currency and models for the rate schedule")
    result = {"currency": rates["currency"], "total": None}
    if not report["calls"] or report["invalid_records"]:
        return result
    total = 0
    for group in report["groups"]:
        price = rates["models"].get(f"{group['provider']}/{group['model']}")
        if (
            not price
            or group["model"] == "unknown"
            or group["unmetered_calls"]
            or group["uncached_input_tokens_measured_calls"] != group["calls"]
        ):
            return result
        for name, field in (
            ("input", "uncached_input_tokens"),
            ("cached", "cached_input_tokens"),
            ("output", "output_tokens"),
        ):
            value = price.get(name)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("invalid or incomplete model rate")
            total += group[field] * value
    result["total"] = total / 1_000_000
    return result


def record_quality_result(*, task_id: str, passed: bool, quality_version: str, cohort: str = "default") -> None:
    """Record an externally evaluated task result; runtime success is not a quality verdict.

    Use telemetry_context(task_id=...) around every LLM call in that task so the
    comparison can verify that all charged attempts belong to the evaluated batch.
    """
    emit(
        {
            "kind": "quality_result",
            "task_hash": input_hash(task_id),
            "passed": passed,
            "quality_version": _safe_label(quality_version),
            "cohort": _safe_label(cohort),
        }
    )


def _usage_totals(events: list[dict[str, object]]) -> dict[str, object]:
    totals: dict[str, object] = {"calls": len(events)}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
        values = [_count(e.get(key)) for e in events]
        totals[key] = sum(v for v in values if v is not None) if any(v is not None for v in values) else None
        totals[f"{key}_measured_calls"] = sum(v is not None for v in values)
    uncached = [
        e["input_tokens"] - e["cached_input_tokens"]
        for e in events
        if _count(e.get("input_tokens")) is not None
        and _count(e.get("cached_input_tokens")) is not None
        and e["input_tokens"] >= e["cached_input_tokens"]
    ]
    totals["uncached_input_tokens"] = sum(uncached) if uncached else None
    totals["uncached_input_tokens_measured_calls"] = len(uncached)
    missing = sum(
        any(_count(e.get(k)) is None for k in ("input_tokens", "cached_input_tokens", "output_tokens")) for e in events
    )
    totals.update(
        unmetered_calls=missing,
        unmetered_rate=missing / len(events) if events else None,
        retry_calls=sum(bool(e.get("retry")) for e in events),
        fallback_calls=sum(bool(e.get("fallback")) for e in events),
        failures=sum(e.get("status") == "error" for e in events),
        latency_p95_ms=_percentile(
            [
                float(e["latency_ms"])
                for e in events
                if type(e.get("latency_ms")) in (int, float) and math.isfinite(e["latency_ms"]) and e["latency_ms"] >= 0
            ],
            0.95,
        ),
        task_hashes=sorted({str(e["task_hash"]) for e in events if e.get("task_hash")}),
        unattributed_calls=sum(not e.get("task_hash") for e in events),
    )
    return totals


def _quality_summary(events: list[dict[str, object]]) -> dict[str, object]:
    # Last verdict wins on resume; a failed re-evaluation must not retain an old pass.
    verdicts = {
        (str(e.get("cohort")), str(e.get("quality_version")), str(e.get("task_hash"))): e.get("passed") is True
        for e in events
        if e.get("task_hash") and e.get("quality_version")
    }
    return {
        "evaluated": len(verdicts),
        "passed": sum(verdicts.values()),
        "verdicts": [
            {"cohort": k[0], "quality_version": k[1], "task_hash": k[2], "passed": v}
            for k, v in sorted(verdicts.items())
        ],
    }


def compare_usage_reports(baseline: dict[str, object], candidate: dict[str, object]) -> dict[str, object]:
    before, after = baseline["totals"], candidate["totals"]
    verdicts = baseline["quality"]["verdicts"]
    same_quality = (
        bool(verdicts) and verdicts == candidate["quality"]["verdicts"] and all(v["passed"] for v in verdicts)
    )
    task_hashes = sorted({v["task_hash"] for v in verdicts})
    attributed = all(t["unattributed_calls"] == 0 and t["task_hashes"] == task_hashes for t in (before, after))
    metered = all(t["calls"] > 0 and t["uncached_input_tokens_measured_calls"] == t["calls"] for t in (before, after))
    eligible = (
        same_quality
        and attributed
        and metered
        and not any(report.get("invalid_records", 0) for report in (baseline, candidate))
    )
    costs = [report.get("cost", {}).get("total") for report in (baseline, candidate)]
    priced = eligible and None not in costs and baseline["cost"]["currency"] == candidate["cost"]["currency"]
    successes = len(task_hashes) if same_quality else 0
    reduction = (
        1 - after["uncached_input_tokens"] / before["uncached_input_tokens"]
        if eligible and before["uncached_input_tokens"]
        else None
    )
    return {
        "quality_equivalent": same_quality,
        "attempts_attributed": attributed,
        "fully_metered_input": metered,
        "successful_tasks": successes,
        "uncached_input_reduction": reduction,
        "baseline_uncached_input_per_success": before["uncached_input_tokens"] / successes if eligible else None,
        "candidate_uncached_input_per_success": after["uncached_input_tokens"] / successes if eligible else None,
        "meets_25_percent_input_reduction": reduction >= 0.25 if reduction is not None else None,
        "total_cost_nonincrease": costs[1] <= costs[0] if priced else None,
        "cost_status": "compared" if priced else "unverified-no-confirmed-rates",
        "baseline_cost": baseline.get("cost"),
        "candidate_cost": candidate.get("cost"),
        "baseline": before,
        "candidate": after,
        "baseline_injected_context": baseline["injected_context"],
        "candidate_injected_context": candidate["injected_context"],
    }


def _budget_recommendations(events: list[dict[str, object]], *, now: datetime | None = None) -> dict[str, object]:
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    days = {(today - timedelta(days=i)).isoformat() for i in range(1, 8)}
    measured = []
    invalid_timestamps = 0
    for event in events:
        try:
            stamp = datetime.fromisoformat(str(event.get("timestamp")))
            if stamp.tzinfo is None:
                raise ValueError("timezone required")
            day = stamp.astimezone(timezone.utc).date().isoformat()
        except ValueError:
            invalid_timestamps += 1
            continue
        if day in days:
            measured.append((day, event))
    observed = {day for day, _ in measured}
    missing = sum(_count(e.get("input_tokens")) is None for _, e in measured)
    ready = observed == days and missing == 0
    result: dict[str, object] = {
        "status": "ready" if ready else "insufficient-measured-seven-day-window",
        "window_start": min(days),
        "window_end": max(days),
        "observed_days": len(observed),
        "calls": len(measured),
        "missing_input_calls": missing,
        "invalid_timestamps": invalid_timestamps,
        "headroom": 1.2,
        "auto_applied": False,
        "estimator": "measured-p95-times-1.2",
        "daily_input_tokens": None,
        "stage_input_tokens": {},
        "daily_stage_input_tokens": {},
    }
    if ready:
        daily = [sum(e["input_tokens"] for d, e in measured if d == day) for day in sorted(days)]
        result["daily_input_tokens"] = math.ceil(_percentile(daily, 0.95) * 1.2)
        for stage in sorted({str(e.get("stage") or "unknown") for _, e in measured}):
            stage_events = [(d, e) for d, e in measured if str(e.get("stage") or "unknown") == stage]
            result["stage_input_tokens"][stage] = math.ceil(
                _percentile([e["input_tokens"] for _, e in stage_events], 0.95) * 1.2
            )
            stage_days = [sum(e["input_tokens"] for d, e in stage_events if d == day) for day in sorted(days)]
            result["daily_stage_input_tokens"][stage] = math.ceil(_percentile(stage_days, 0.95) * 1.2)
    return result
