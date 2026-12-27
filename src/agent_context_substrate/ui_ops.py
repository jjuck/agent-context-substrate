"""Read-only operational data for the local UI."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any

from .health import JOB_DATABASES
from .hook_trace import read_hook_jobs, summarize_hook_traces
from .token_telemetry import TELEMETRY_ENV, _confirmed_cost, _safe_label, read_usage_report
from .ui_safe import check, mask


def _time(value: object) -> str | None:
    try:
        when = datetime.fromisoformat(str(value))
        return when.astimezone(timezone.utc).isoformat() if when.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _label(value: object) -> str:
    return mask(_safe_label(value))


def _add_gap(gaps: list[dict], stage: str, reason: str, time: object = None) -> None:
    gaps.append({"stage": stage, "reason": reason, "time": _time(time)})


def _checked_jobs(path: Path, root: Path) -> dict[int, dict[str, Any]]:
    # SQLite mode=ro can still create or modify WAL sidecars. Immutable readers
    # avoid those writes, but the database file alone may omit committed jobs.
    def require_checkpoint() -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = check(path.with_name(path.name + suffix), root)
            if suffix != "-shm" and sidecar.exists() and sidecar.stat().st_size:
                raise sqlite3.OperationalError("Queue changes have not been checkpointed")

    require_checkpoint()
    jobs = read_hook_jobs(path, immutable=True)
    require_checkpoint()
    return jobs


def _hooks(root: Path, gaps: list[dict]) -> tuple[int | None, int | None, str | None]:
    counts: Counter[str] = Counter()
    queue_unknown = False
    successes = []
    index = root / "data" / "index"

    def artifact_exists(path: Path) -> bool:
        try:
            return check(path if path.is_absolute() else root / path, root).is_file()
        except (OSError, ValueError):
            return False

    def read_jobs(path: Path) -> dict[int, dict[str, Any]]:
        try:
            jobs = _checked_jobs(path, root)
        except (OSError, ValueError) as exc:
            raise sqlite3.OperationalError("Queue unavailable") from exc
        counts.update(str(job["status"]) for job in jobs.values())
        return jobs

    for adapter, filename in JOB_DATABASES.items():
        # The hook reader checks existence before opening the file.
        try:
            check(index / filename, root)
        except (OSError, ValueError):
            _add_gap(gaps, adapter, "unreadable_queue")
            queue_unknown = True
            continue
        try:
            log = check(index / f"{adapter}_hook_events.jsonl", root)
        except (OSError, ValueError):
            _add_gap(gaps, adapter, "unreadable_log")
            log = None
        if log is None:
            path = index / filename
            try:
                if path.exists():
                    read_jobs(path)
            except sqlite3.Error:
                _add_gap(gaps, adapter, "unreadable_queue")
                queue_unknown = True
            continue
        report = summarize_hook_traces(
            root, adapter, event_log_path=log, read_jobs=read_jobs, artifact_exists=artifact_exists
        )
        if (stamp := _time(report["last_success_at"])) is not None:
            successes.append(stamp)
        unreadable_queue = any(item["code"] == "unreadable_queue" for item in report["diagnostics"])
        queue_unknown |= unreadable_queue
        for diagnostic in report["diagnostics"]:
            code = diagnostic["code"]
            reason = diagnostic.get("failure_reason", code)
            _add_gap(gaps, adapter, reason, diagnostic.get("timestamp"))
        for trace in report["traces"]:
            # A Stop receipt alone can't tell whether an enqueued job is overdue
            # when the queue failed to provide its current state.
            if unreadable_queue and trace["status"] in {"enqueued", "refreshed", "retry"}:
                continue
            if trace["warning"]:
                reason = trace.get("failure_reason") or (
                    "missing_artifact" if trace["status"] in {"completed", "finalized"} else "unresolved_hook"
                )
                _add_gap(gaps, adapter, _label(reason), trace["received_at"])
    pending = sum(counts[status] for status in ("queued", "leased", "retry"))
    return (
        None if queue_unknown else pending,
        None if queue_unknown else counts["retry"],
        max(successes, default=None),
    )


def _usage(root: Path, gaps: list[dict]) -> tuple[list[dict], list[str]]:
    index = root / "data" / "index"
    location = os.getenv(TELEMETRY_ENV, "").strip()
    try:
        path = Path(location).expanduser().absolute() if location else index / "token_telemetry.jsonl"
        path = check(path, root)
        report = read_usage_report(path)
    except (OSError, ValueError, OverflowError, RuntimeError):
        _add_gap(gaps, "telemetry", "unreadable_telemetry")
        return [], []
    try:
        rates_path = check(index / "token_rates.json", root)
        rates = json.loads(rates_path.read_text(encoding="utf-8-sig")) if rates_path.is_file() else None
    except (OSError, ValueError):
        _add_gap(gaps, "telemetry", "unreadable_rates")
        rates = None
    if report["invalid_records"]:
        _add_gap(gaps, "telemetry", "invalid_telemetry_record")
    usage = []
    for group in report["groups"]:
        calls = group["calls"]
        measured = all(group[f"{kind}_tokens_measured_calls"] == calls for kind in ("input", "output"))
        cost = None
        currency = None
        if rates is not None:
            try:
                priced = _confirmed_cost({**report, "calls": calls, "groups": [group]}, rates)
                if priced["total"] is not None and math.isfinite(priced["total"]):
                    cost = priced["total"]
                    currency = _label(priced["currency"])
            except (ValueError, TypeError, AttributeError, OverflowError):
                _add_gap(gaps, "telemetry", "invalid_rates")
        usage.append(
            {
                "stage": _label(group["stage"]),
                "provider": _label(group["provider"]),
                "model": _label(group["model"]),
                "calls": calls,
                "tokens": group["input_tokens"] + group["output_tokens"] if measured else None,
                "missing": group["unmetered_calls"],
                "cost": cost,
                "currency": currency,
            }
        )
    budgets = [
        f"{_label(stage)}: {count} budget exhaustion event(s)"
        for stage, count in sorted(report["budget_exhausted_events"].items())
    ]
    return usage, budgets


def operations(root: Path) -> dict[str, Any]:
    root = check(root.absolute(), root.absolute())
    gaps: list[dict] = []
    pending, retries, last_success = _hooks(root, gaps)
    usage, budgets = _usage(root, gaps)
    return {
        "gaps": sorted(gaps, key=lambda gap: gap["time"] or "", reverse=True),
        "usage": usage,
        "pending": pending,
        "retries": retries,
        "budgets": budgets,
        "last_success": last_success,
    }
