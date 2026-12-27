"""Aggregate-only comparison of independently observed Codex Stops and durable receipts."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from .safe_paths import is_safe_project_artifact_path

_RECOVERY_LIMIT = 1024 * 1024


def _expected_pairs(path: Path) -> tuple[list[tuple[str, str]], int]:
    line = 1
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            if next(reader, None) != ["session_id", "turn_id"]:
                raise ValueError("expected-stops CSV header must be session_id,turn_id")
            pairs: list[tuple[str, str]] = []
            seen: set[tuple[str, str]] = set()
            duplicates = 0
            for row in reader:
                line = reader.line_num
                if len(row) != 2 or any(not key or any(ch.isspace() or not ch.isprintable() for ch in key) for key in row):
                    raise ValueError(f"invalid expected-stops CSV identifiers at line {line}")
                pair = (row[0], row[1])
                if pair in seen:
                    duplicates += 1
                else:
                    pairs.append(pair)
                    seen.add(pair)
    except OSError as exc:
        raise ValueError("expected-stops CSV could not be opened") from exc
    except (UnicodeError, csv.Error) as exc:
        raise ValueError(f"invalid expected-stops CSV near line {line}") from exc
    if not pairs:
        raise ValueError("expected-stops CSV must contain at least one row")
    return pairs, duplicates


def _event_index(path: Path) -> tuple[dict, dict, bool, int]:
    keyed = defaultdict(list)
    traced = defaultdict(list)
    invalid = 0
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict) or not isinstance(event.get("status"), str):
                        raise ValueError("invalid hook event")
                except ValueError:
                    invalid += 1
                    continue
                if event.get("hook_event_name") != "Stop":
                    continue
                session, turn, trace = (event.get(field) for field in ("session_id", "turn_id", "trace_id"))
                if isinstance(session, str) and isinstance(turn, str) and session and turn:
                    keyed[(session, turn)].append((number, event))
                if isinstance(trace, str) and trace:
                    traced[trace].append(event)
    except (OSError, UnicodeError):
        return {}, {}, False, invalid
    return keyed, traced, True, invalid


def _queue_snapshot(path: Path) -> dict | None:
    def checkpointed() -> bool:
        for suffix in ("-wal", "-journal"):
            try:
                if path.with_name(path.name + suffix).stat().st_size:
                    return False
            except FileNotFoundError:
                continue
        return True

    try:
        if not checkpointed():
            return None
        before = path.stat()
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            jobs = {row["id"]: dict(row) for row in db.execute(
                "SELECT id, thread_id, status, superseded_by_job_id, completion_artifacts_json, payload_json FROM codex_jobs"
            )}
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or not checkpointed():
            return None
        return jobs
    except (OSError, sqlite3.Error, ValueError):
        return None


def _job_id(value: object) -> bool:
    return type(value) is int and value > 0


def _verified_recovery(path_value: object, root: Path, session: str) -> bool:
    if not isinstance(path_value, str) or not Path(path_value).is_absolute():
        return False
    try:
        path = Path(path_value)
        if not path.is_relative_to(root) or path.suffix.lower() != ".json":
            return False
        path = path.resolve()
        if not is_safe_project_artifact_path(path, root, "data", "exports", "recovery") or not path.is_file():
            return False
        with path.open("rb") as stream:
            content = stream.read(_RECOVERY_LIMIT + 1)
        if len(content) > _RECOVERY_LIMIT:
            return False
        brief = json.loads(content)
    except (OSError, RuntimeError, ValueError):
        return False
    if not isinstance(brief, dict) or brief.get("session_id") != session:
        return False
    packet = brief.get("packet_id")
    return (
        isinstance(packet, str) and bool(packet.strip()) and isinstance(brief.get("task_title"), str)
        and all(
            isinstance(brief.get(field), list) and all(isinstance(item, str) for item in brief[field])
            for field in ("progress", "next_actions", "provenance")
        )
    )


def _registered_for(job: dict, key: tuple[str, str], trace: str) -> bool:
    if job.get("thread_id") != key[0]:
        return False
    try:
        payload = json.loads(job.get("payload_json", ""))
    except (ValueError, TypeError):
        return False
    return isinstance(payload, dict) and (payload.get("turn_id"), payload.get("trace_id")) == (key[1], trace)


def _completion(jobs: dict, first: int, session: str, root: Path) -> tuple[int, bool] | None:
    visited: set[int] = set()
    current = first
    while current not in visited:
        visited.add(current)
        job = jobs.get(current)
        if not job or job.get("thread_id") != session:
            return None
        successor = job.get("superseded_by_job_id")
        if job["status"] == "superseded" and _job_id(successor):
            current = successor
            continue
        if job["status"] != "completed" or successor is not None:
            return None
        try:
            artifacts = json.loads(job.get("completion_artifacts_json", ""))
        except (ValueError, TypeError):
            return None
        if isinstance(artifacts, dict) and _verified_recovery(artifacts.get("recovery_json_path"), root, session):
            return current, current != first
        return None
    return None


def audit_expected_stops(
    project_root: Path | str, expected_path: Path, *, event_log_path: Path | None = None
) -> dict[str, object]:
    pairs, duplicate_expectations = _expected_pairs(expected_path.expanduser())
    root = Path(project_root).resolve()
    index = root / "data" / "index"
    keyed, traced, log_available, invalid = _event_index(event_log_path or index / "codex_hook_events.jsonl")
    jobs = _queue_snapshot(index / "codex_jobs.sqlite3")
    # Multiple independent receipts may resolve through one terminal job only when each
    # has its own registered job and the queue records the explicit supersession.
    registrations = Counter(
        event.get("job_id")
        for records in keyed.values()
        for _, event in records
        if event["status"] == "enqueued" and _job_id(event.get("job_id"))
    )
    count: Counter[str] = Counter()
    positions = []
    for key in pairs:
        records = keyed.get(key, [])
        receipts = [(number, e) for number, e in records if e["status"] == "received"]
        if len(receipts) > 1:
            count["ambiguous"] += 1
            count["duplicate_receipts"] += len(receipts) - 1
            continue
        if not receipts:
            outcome = "pre_enqueue_failures" if records and all(
                e["status"] == "failed" and not _job_id(e.get("job_id")) for _, e in records
            ) else "missing"
            count[outcome] += 1
            continue
        number, receipt = receipts[0]
        positions.append(number)
        try:
            timestamp_ok = datetime.fromisoformat(receipt.get("timestamp", "")).tzinfo is not None
        except (TypeError, ValueError):
            timestamp_ok = False
        trace = receipt.get("trace_id")
        if not timestamp_ok or not isinstance(trace, str) or not trace:
            count["unresolved"] += 1
            continue
        chain_events = traced[trace]
        if any((e.get("session_id"), e.get("turn_id")) != key for e in chain_events):
            count["ambiguous"] += 1
            continue
        enqueued = [(i, e) for i, e in records if e["status"] == "enqueued"]
        if not enqueued and any(e["status"] == "failed" and not _job_id(e.get("job_id")) for e in chain_events):
            count["pre_enqueue_failures"] += 1
            continue
        if len(enqueued) > 1:
            count["ambiguous"] += 1
            continue
        if not enqueued:
            count["unresolved"] += 1
            continue
        enqueue_index, enqueue = enqueued[0]
        first = enqueue.get("job_id")
        if not _job_id(first) or enqueue.get("trace_id") != trace or enqueue_index <= number:
            count["ambiguous"] += 1
            continue
        if registrations[first] > 1:
            count["ambiguous"] += 1
            continue
        if any(i < enqueue_index and e["status"] == "failed" and not _job_id(e.get("job_id")) for i, e in records):
            count["pre_enqueue_failures"] += 1
            continue
        initial_job = (jobs or {}).get(first)
        if initial_job is not None and not _registered_for(initial_job, key, trace):
            count["ambiguous"] += 1
            continue
        completion = _completion(jobs or {}, first, key[0], root)
        if completion is None:
            count["unresolved"] += 1
            continue
        final, superseded = completion
        direct_receipt = any(
            i > enqueue_index and e["status"] == "finalized" and e.get("trace_id") == trace and e.get("job_id") == final
            for i, e in records
        )
        if not superseded and not direct_receipt:
            count["unresolved"] += 1
        else:
            count["verified_superseded" if superseded else "verified_direct"] += 1
    order_matches = positions == sorted(positions) if len(positions) == len(pairs) else None
    verified = count["verified_direct"] + count["verified_superseded"]
    all_verified = verified == len(pairs) and order_matches is True and not duplicate_expectations and not invalid
    intervening = None
    if order_matches is True and not invalid:
        expected = set(pairs)
        intervening = sum(
            positions[0] < i < positions[-1] and event["status"] == "received"
            and isinstance(event.get("trace_id"), str) and bool(event["trace_id"]) and not event.get("workspace_excluded")
            for key, records in keyed.items() if key not in expected
            for i, event in records
        )
    return {
        "expected_rows": len(pairs) + duplicate_expectations,
        "distinct_expectations": len(pairs),
        "duplicate_expectations": duplicate_expectations,
        **{name: count[name] for name in (
            "missing", "ambiguous", "duplicate_receipts", "pre_enqueue_failures",
            "unresolved", "verified_direct", "verified_superseded",
        )},
        "verified_completed": verified,
        "receipt_order_matches": order_matches,
        "log_available": log_available,
        "invalid_log_records": invalid,
        "queue_available": jobs is not None,
        "all_expected_verified": all_verified,
        "twenty_expected_verified": all_verified and len(pairs) == 20,
        "unlisted_intervening_receipts": intervening,
        "app_provenance": "operator_provided_not_verified",
    }
