"""Opt-in, content-free LLM attempt telemetry. No prompts, responses or paths are stored.

Set ACS_TOKEN_TELEMETRY_PATH to a local JSONL file to enable. Input counts include
cache reads (and Claude cache writes); cached counts are a subset, never added again.
Missing counts remain null and reports state their denominators.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import math
import os
import re
import threading
import time
from typing import Callable, Iterator

from .token_budget import BudgetExceeded, estimate_input_tokens, reserve_input

TELEMETRY_ENV = "ACS_TOKEN_TELEMETRY_PATH"
TASK_FINGERPRINT_ENV = "ACS_TELEMETRY_TASK_FINGERPRINT"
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
    return text if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,119}", text) else "unknown"


def _fingerprint(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value):
        return value.lower()
    return None


def _declared_fingerprint(context: dict[str, object]) -> object:
    return context.get("task_fingerprint", os.environ.get(TASK_FINGERPRINT_ENV))


def _quality_label(value: object) -> bool:
    return isinstance(value, str) and value != "unknown" and _safe_label(value) == value


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _usage_complete(event: dict[str, object]) -> bool:
    return event.get("usage_incomplete", False) is False


def _nonnegative_number(value: object) -> bool:
    if type(value) is int:
        return value >= 0
    return type(value) is float and math.isfinite(value) and value >= 0


def emit(event: dict[str, object], *, required: bool = False) -> None:
    path = os.environ.get(TELEMETRY_ENV, "").strip()
    if not path:
        if required:
            raise ValueError(f"set {TELEMETRY_ENV} before recording a verdict")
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
        if required:
            raise
        # Runtime telemetry must never break a worker or hook.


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
            fingerprint = _fingerprint(_declared_fingerprint(self.context))
            if fingerprint is not None:
                self.event["task_fingerprint"] = fingerprint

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

    def usage(self, tokens: dict[str, object], *, complete: bool = True) -> None:
        for source, target in (
            ("input", "input_tokens"),
            ("cached", "cached_input_tokens"),
            ("output", "output_tokens"),
        ):
            self.event[target] = _count(tokens.get(source))
        cached, total = self.event["cached_input_tokens"], self.event["input_tokens"]
        if isinstance(cached, int) and isinstance(total, int) and cached > total:
            self.event["cached_input_tokens"] = None
        if "cache_creation" in tokens:
            self.event["cache_creation_input_tokens"] = _count(tokens["cache_creation"])
        if not complete:
            self.event["usage_incomplete"] = True

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None:
            self.event["status"] = "error"
        self.event["latency_ms"] = round((time.perf_counter() - self.start) * 1000, 3)
        # A router around an instrumented CLI must not double-count the same call.
        if not getattr(self, "children", 0):
            if self.reservation is not None:
                self.reservation.settle(self.event["input_tokens"] if _usage_complete(self.event) else None)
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


def _utc_date(timestamp: object) -> date | None:
    if not isinstance(timestamp, str):
        return None
    try:
        stamp = datetime.fromisoformat(timestamp)
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc).date()
    except (ValueError, OverflowError):
        pass
    return None


def read_usage_report(
    path: Path | str, *, baseline_path: Path | str | None = None, rates: dict | None = None, now: datetime | None = None
) -> dict[str, object]:
    groups: dict[tuple[str, str, str], list[dict[str, object]]] = {}
    injected: list[dict[str, object]] = []
    fallbacks: dict[str, int] = {}
    attempts: list[dict[str, object]] = []
    quality: dict[str, dict[tuple[str, str], tuple[bool, str | None]]] = {}
    exhausted: dict[str, int] = {}
    unknown_usage_dates: list[date | None] = []
    invalid = 0
    try:
        stream = Path(path).expanduser().open("rb")
    except FileNotFoundError:
        stream = ()
    try:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                invalid += 1
                unknown_usage_dates.append(None)
                continue
            if (
                not isinstance(event, dict)
                or type(event.get("schema_version")) is not int
                or event["schema_version"] != 1
            ):
                invalid += 1
                unknown_usage_dates.append(_utc_date(event.get("timestamp")) if isinstance(event, dict) else None)
                continue
            if event.get("kind") == "injected_context":
                injected.append(event)
            elif event.get("kind") == "fallback":
                stage = str(event.get("stage") or "unknown")
                fallbacks[stage] = fallbacks.get(stage, 0) + 1
            elif event.get("kind") == "llm_attempt":
                task_hash = event.get("task_hash")
                if isinstance(task_hash, str) and task_hash:
                    # A review in an append-only log can cover only preceding attempts.
                    quality.pop(task_hash, None)
                else:
                    event["task_hash"] = None
                total = _count(event.get("input_tokens"))
                cached = _count(event.get("cached_input_tokens"))
                if total is not None and cached is not None and cached > total:
                    event["cached_input_tokens"] = None
                attempts.append(event)
                key = tuple(str(event.get(k) or "unknown") for k in ("stage", "provider", "model"))
                groups.setdefault(key, []).append(event)
            elif event.get("kind") == "quality_result":
                task_hash, cohort, version = (event.get(key) for key in ("task_hash", "cohort", "quality_version"))
                if (
                    not isinstance(task_hash, str)
                    or not task_hash
                    or not _quality_label(cohort)
                    or not _quality_label(version)
                    or type(event.get("passed")) is not bool
                ):
                    invalid += 1
                    continue
                quality.setdefault(task_hash, {})[cohort, version] = (
                    event["passed"],
                    _fingerprint(event.get("task_fingerprint")),
                )
            elif event.get("kind") == "budget_exhausted":
                stage = str(event.get("stage") or "unknown")
                exhausted[stage] = exhausted.get(stage, 0) + 1
            else:
                invalid += 1
                unknown_usage_dates.append(_utc_date(event.get("timestamp")))
    finally:
        if hasattr(stream, "close"):
            stream.close()
    rows = []
    for (stage, provider, model), events in sorted(groups.items()):
        row: dict[str, object] = {"stage": stage, "provider": provider, "model": model, "calls": len(events)}
        row.update(_token_totals(events))
        if provider == "claude":
            _record_token_total(
                row, "cache_creation_input_tokens", events, lambda e: _count(e.get("cache_creation_input_tokens"))
            )
        row.update(
            failures=sum(e.get("status") == "error" for e in events),
            fallback_calls=sum(bool(e.get("fallback")) for e in events),
            retry_calls=sum(bool(e.get("retry")) for e in events),
        )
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
        "budget_recommendations": _budget_recommendations(attempts, unknown_usage_dates=unknown_usage_dates, now=now),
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
    if not isinstance(rates, dict) or not isinstance(rates.get("models"), dict):
        raise ValueError("provide currency and models for the rate schedule")
    currency = rates.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        raise ValueError("provide currency and models for the rate schedule")
    result = {"currency": currency, "total": None}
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
        if group["provider"] == "claude" and (
            group["cache_creation_input_tokens"] != 0
            or group["cache_creation_input_tokens_measured_calls"] != group["calls"]
        ):
            return result
        if not isinstance(price, dict):
            raise ValueError("invalid or incomplete model rate")
        for name, field in (
            ("input", "uncached_input_tokens"),
            ("cached", "cached_input_tokens"),
            ("output", "output_tokens"),
        ):
            value = price.get(name)
            if not _nonnegative_number(value):
                raise ValueError("invalid or incomplete model rate")
            try:
                total += group[field] * value
            except OverflowError:
                return result
    try:
        cost = total / 1_000_000
    except OverflowError:
        return result
    if math.isfinite(cost):
        result["total"] = cost
    return result


def record_quality_result(*, task_id: str, passed: bool, quality_version: str, cohort: str = "default") -> None:
    """Record an externally evaluated task result; runtime success is not a quality verdict.

    Use telemetry_context(task_id=...) around every LLM call in that task so the
    comparison can verify that all charged attempts belong to the evaluated batch.
    Provide the same digest of the fixed task inputs for calls and their review.
    """
    if not task_id or type(passed) is not bool:
        raise ValueError("provide a task ID and pass/fail verdict")
    if not _quality_label(quality_version) or not _quality_label(cohort):
        raise ValueError("provide a valid quality version and cohort")
    event = {
        "kind": "quality_result",
        "task_hash": input_hash(task_id),
        "passed": passed,
        "quality_version": quality_version,
        "cohort": cohort,
    }
    declared = _declared_fingerprint(_context.get())
    fingerprint = _fingerprint(declared)
    if declared not in (None, "") and fingerprint is None:
        raise ValueError("task fingerprint must be a 64-character SHA-256 digest")
    if fingerprint is not None:
        event["task_fingerprint"] = fingerprint
    emit(event, required=True)


def _record_token_total(
    totals: dict[str, object],
    key: str,
    events: list[dict[str, object]],
    count: Callable[[dict[str, object]], int | None],
) -> None:
    recorded = [(value, _usage_complete(event)) for event in events if (value := count(event)) is not None]
    totals[key] = sum(value for value, _ in recorded) if recorded else None
    totals[f"{key}_measured_calls"] = sum(complete for _, complete in recorded)


def _uncached_count(event: dict[str, object]) -> int | None:
    total = _count(event.get("input_tokens"))
    cached = _count(event.get("cached_input_tokens"))
    if total is None or cached is None or cached > total:
        return None
    return total - cached


def _token_totals(events: list[dict[str, object]]) -> dict[str, object]:
    totals: dict[str, object] = {}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
        _record_token_total(totals, key, events, lambda e: _count(e.get(key)))
    _record_token_total(totals, "uncached_input_tokens", events, _uncached_count)
    missing = sum(
        not _usage_complete(e)
        or any(_count(e.get(k)) is None for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
        for e in events
    )
    totals.update(unmetered_calls=missing, unmetered_rate=missing / len(events) if events else None)
    return totals


def _usage_totals(events: list[dict[str, object]]) -> dict[str, object]:
    totals = {"calls": len(events), **_token_totals(events)}
    task_fingerprints: dict[str, str | None] = {}
    for event in events:
        task_hash = event.get("task_hash")
        if isinstance(task_hash, str) and task_hash:
            fingerprint = _fingerprint(event.get("task_fingerprint"))
            previous = task_fingerprints.setdefault(task_hash, fingerprint)
            if fingerprint != previous:
                task_fingerprints[task_hash] = None
    totals.update(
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
        task_fingerprints=task_fingerprints,
        unattributed_calls=sum(not e.get("task_hash") for e in events),
    )
    return totals


def _quality_summary(quality: dict[str, dict[tuple[str, str], tuple[bool, str | None]]]) -> dict[str, object]:
    verdicts = sorted(
        (cohort, version, task_hash, passed)
        for task_hash, results in quality.items()
        for (cohort, version), (passed, _) in results.items()
    )
    return {
        "evaluated": len(verdicts),
        "passed": sum(passed for _, _, _, passed in verdicts),
        "task_fingerprints": {
            task_hash: fingerprint
            for task_hash, results in quality.items()
            if len(results) == 1
            for _, fingerprint in results.values()
        },
        "verdicts": [
            {"cohort": cohort, "quality_version": version, "task_hash": task_hash, "passed": passed}
            for cohort, version, task_hash, passed in verdicts
        ],
    }


def _task_identity_matches(task_hashes: list[str], *records: dict) -> bool | None:
    if not task_hashes:
        return None
    expected_tasks = set(task_hashes)
    fingerprints = [record.get("task_fingerprints") for record in records]
    for mapping in fingerprints:
        if (
            not isinstance(mapping, dict)
            or mapping.keys() != expected_tasks
            or any(_fingerprint(value) is None for value in mapping.values())
        ):
            return None
    return all(mapping == fingerprints[0] for mapping in fingerprints)


def compare_usage_reports(baseline: dict[str, object], candidate: dict[str, object]) -> dict[str, object]:
    before, after = baseline["totals"], candidate["totals"]
    verdicts = baseline["quality"]["verdicts"]
    task_hashes = sorted({v["task_hash"] for v in verdicts})
    same_quality = (
        bool(verdicts)
        and len(task_hashes) == len(verdicts)
        and verdicts == candidate["quality"]["verdicts"]
        and all(v["passed"] is True for v in verdicts)
    )
    attributed = all(
        _count(t.get("unattributed_calls")) == 0 and t.get("task_hashes") == task_hashes for t in (before, after)
    )
    metered = all(
        _count(t.get("calls"))
        and _count(t.get("uncached_input_tokens_measured_calls")) == t["calls"]
        and _count(t.get("uncached_input_tokens")) is not None
        for t in (before, after)
    )
    matched = (
        same_quality and attributed and not any(report.get("invalid_records", 0) for report in (baseline, candidate))
    )
    eligible = matched and metered
    cost_reports = [report.get("cost") for report in (baseline, candidate)]
    costs = [cost.get("total") if isinstance(cost, dict) else None for cost in cost_reports]
    currencies = [cost.get("currency") if isinstance(cost, dict) else None for cost in cost_reports]
    priced = (
        eligible
        and all(_nonnegative_number(cost) for cost in costs)
        and all(_count(t.get("unmetered_calls")) == 0 for t in (before, after))
        and isinstance(currencies[0], str)
        and bool(currencies[0].strip())
        and currencies[0] == currencies[1]
    )
    successes = len(task_hashes) if matched else 0
    reduction = (
        1 - after["uncached_input_tokens"] / before["uncached_input_tokens"]
        if eligible and before["uncached_input_tokens"]
        else None
    )
    meets_reduction = (
        after["uncached_input_tokens"] * 4 <= before["uncached_input_tokens"] * 3 if reduction is not None else None
    )
    cost_nonincrease = costs[1] <= costs[0] if priced else None
    identity_matches = _task_identity_matches(task_hashes, before, after, baseline["quality"], candidate["quality"])
    adoption = "unmeasured"
    if identity_matches is True and meets_reduction is not None and cost_nonincrease is not None:
        adoption = "passed" if meets_reduction and cost_nonincrease else "failed"
    return {
        "quality_equivalent": same_quality,
        "attempts_attributed": attributed,
        "fully_metered_input": metered,
        "successful_tasks": successes,
        "uncached_input_reduction": reduction,
        "baseline_uncached_input_per_success": before["uncached_input_tokens"] / successes if eligible else None,
        "candidate_uncached_input_per_success": after["uncached_input_tokens"] / successes if eligible else None,
        "meets_25_percent_input_reduction": meets_reduction,
        "total_cost_nonincrease": cost_nonincrease,
        "task_identity_matched": identity_matches,
        "cost_adoption_status": adoption,
        "cost_status": "compared" if priced else "unverified-no-confirmed-rates",
        "baseline_cost": baseline.get("cost"),
        "candidate_cost": candidate.get("cost"),
        "baseline": before,
        "candidate": after,
        "baseline_injected_context": baseline["injected_context"],
        "candidate_injected_context": candidate["injected_context"],
    }


def _budget_recommendations(
    events: list[dict[str, object]], *, unknown_usage_dates: list[date | None], now: datetime | None = None
) -> dict[str, object]:
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    days = {today - timedelta(days=i) for i in range(1, 8)}
    measured = []
    invalid_timestamps = 0
    for event in events:
        day = _utc_date(event.get("timestamp"))
        if day is None:
            invalid_timestamps += 1
            continue
        if day in days:
            measured.append((day, event))
    observed = {day for day, _ in measured}
    missing = sum(not _usage_complete(e) or _count(e.get("input_tokens")) is None for _, e in measured)
    unclassified = sum(day is None or day in days for day in unknown_usage_dates)
    ready = observed == days and missing == 0 and invalid_timestamps == 0 and unclassified == 0
    result: dict[str, object] = {
        "status": "ready" if ready else "insufficient-measured-seven-day-window",
        "window_start": min(days).isoformat(),
        "window_end": max(days).isoformat(),
        "observed_days": len(observed),
        "calls": len(measured),
        "missing_input_calls": missing,
        "invalid_timestamps": invalid_timestamps,
        "unclassified_usage_records": unclassified,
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
