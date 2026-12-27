"""Compare Codex Desktop turn metadata with ACS Stop receipts, in aggregate."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile

from agent_context_substrate.hook_audit import audit_expected_stops


_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_ROLLOUT_NAME = re.compile(rf"rollout-[0-9]{{4}}(?:-[0-9]{{2}}){{2}}T[0-9]{{2}}(?:-[0-9]{{2}}){{2}}-({_UUID})\.jsonl")
_LIFECYCLE = {"task_started", "task_complete", "turn_aborted", "task_aborted"}
_MAX_RECORD_BYTES = 16 * 1024 * 1024
_COUNTERS = (
    "scoped_vscode_threads", "validated_desktop_rollouts", "non_desktop_rollouts", "rollout_identity_mismatches",
    "duplicate_thread_rows", "derived_rollouts", "unavailable_rollouts", "unsupported_rollouts", "changed_rollouts",
    "appended_rollouts", "partial_records",
    "invalid_records", "invalid_turn_markers", "duplicate_turn_markers", "incomplete_turns", "out_of_order_turns",
    "aborted_turns", "in_progress_turns", "conflicting_terminal_turns", "crossing_since_turns", "completion_time_ties",
)


class AuditUnavailable(ValueError):
    """A diagnostic code safe to include in the aggregate report."""


def _absolute_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    if os.name == "nt":
        value = value.replace("/", "\\")
        if value[:8].lower() == "\\\\?\\unc\\":
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
            if re.match(r"^[A-Za-z]:\\", value) is None:
                return None
        if value.startswith("\\\\.\\"):
            return None
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        return None
    if os.name == "nt" and any(":" in part or part.endswith((".", " ")) for part in path.parts[1:]):
        return None
    return path


def _scope_key(value: object) -> str | None:
    path = _absolute_path(value)
    return os.path.normcase(str(path)) if path is not None else None


def _direct_path(value: object, *, strict: bool = True) -> Path:
    path = _absolute_path(value)
    if path is None or path.resolve(strict=strict) != path:
        raise AuditUnavailable("invalid_or_redirected_path")
    return path


def _regular_file(path: Path) -> os.stat_result:
    _direct_path(str(path))
    details = path.stat()
    if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise AuditUnavailable("invalid_or_redirected_file")
    return details


def _load_scope(config_path: str, codex_home: Path, workspace_values: list[str]) -> tuple[Path, Path, set[str]]:
    path = _direct_path(config_path)
    if path.name != "local_config.json":
        raise AuditUnavailable("local_config_required")
    _regular_file(path)
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or config.get("workspace_scope") != "restricted":
        raise AuditUnavailable("restricted_local_config_required")
    if "codex_home" in config and _scope_key(config["codex_home"]) != _scope_key(str(codex_home)):
        raise AuditUnavailable("configured_codex_home_mismatch")
    project_root = _direct_path(config.get("project_root"))
    if not project_root.is_dir():
        raise AuditUnavailable("configured_project_root_missing")
    configured_roots = config.get("allowed_workspace_roots", [])
    if isinstance(configured_roots, str):
        configured_roots = [configured_roots]
    if not isinstance(configured_roots, list):
        raise AuditUnavailable("invalid_configured_workspace_roots")
    allowed = {_scope_key(value) for value in [str(project_root), *configured_roots]}
    roots = set()
    for value in workspace_values:
        key = _scope_key(value)
        if key is None or key not in allowed:
            raise AuditUnavailable("workspace_must_match_configured_root")
        _direct_path(value, strict=False)
        roots.add(key)

    index = _direct_path(str(project_root / "data" / "index"), strict=False)
    log_value = config.get("hook_event_log_path", str(index / "codex_hook_events.jsonl"))
    log_path = _absolute_path(log_value)
    if log_path is None or not log_path.is_relative_to(index):
        raise AuditUnavailable("hook_log_must_be_under_project_index")
    for file in (log_path, index / "codex_jobs.sqlite3"):
        try:
            _regular_file(file)
        except FileNotFoundError:
            _direct_path(str(file), strict=False)
    return project_root, log_path, roots


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp required")
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("timestamp requires an explicit time zone")
    return timestamp.astimezone(timezone.utc)


def _database_rows(state: Path, roots: set[str]) -> list[tuple[str, str, str]]:
    _regular_file(state)
    with state.open("rb") as stream:
        header = stream.read(20)
    if len(header) != 20 or header[:16] != b"SQLite format 3\x00":
        raise AuditUnavailable("state_database_invalid")
    # Opening a WAL database without its sidecars can create files even with mode=ro.
    if header[18:20] == b"\x02\x02" or state.with_name(state.name + "-wal").exists():
        try:
            for suffix in ("-wal", "-shm"):
                _regular_file(state.with_name(state.name + suffix))
        except FileNotFoundError as exc:
            raise AuditUnavailable("state_database_wal_sidecars_unavailable") from exc
    journal = state.with_name(state.name + "-journal")
    if journal.exists() and _regular_file(journal).st_size:
        raise AuditUnavailable("state_database_rollback_journal_active")

    with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        db.create_function("workspace_key", 1, _scope_key, deterministic=True)
        table = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='threads'").fetchone()
        if not table or not table[0].lstrip().upper().startswith("CREATE TABLE"):
            raise AuditUnavailable("state_database_threads_table_unavailable")
        placeholders = ", ".join("?" for _ in roots)
        return db.execute(
            "SELECT id, cwd, rollout_path FROM threads WHERE source COLLATE BINARY = 'vscode' "
            f"AND workspace_key(cwd) COLLATE BINARY IN ({placeholders})",
            sorted(roots),
        ).fetchall()


def _read_record(line: bytes) -> dict:
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("record must be a JSON object")
    kind = value.get("type")
    payload = value.get("payload")
    if not isinstance(payload, dict):
        return {"type": kind}
    if kind == "session_meta":
        fields = ("id", "cwd", "source", "originator", "forked_from_id", "parent_thread_id")
    elif kind == "event_msg":
        fields = ("type", "turn_id")
    else:
        return {"type": kind}
    return {"type": kind, "timestamp": value.get("timestamp"), "payload": {key: payload.get(key) for key in fields}}


def _rollout_identity(record: dict, session: str, cwd: str) -> str | None:
    meta = record.get("payload")
    if record.get("type") != "session_meta" or not isinstance(meta, dict):
        return "rollout_identity_mismatches"
    if meta.get("originator") != "Codex Desktop" or meta.get("source") != "vscode":
        return "non_desktop_rollouts"
    if meta.get("id") != session or _scope_key(meta.get("cwd")) != _scope_key(cwd):
        return "rollout_identity_mismatches"
    if meta.get("forked_from_id") or meta.get("parent_thread_id"):
        return "derived_rollouts"
    return None


def _turn_marker(record: dict, cutoff: datetime, counts: Counter) -> tuple[str, str, datetime] | None:
    payload = record.get("payload")
    if record.get("type") != "event_msg" or not isinstance(payload, dict):
        return None
    marker = payload.get("type")
    if not isinstance(marker, str) or marker not in _LIFECYCLE:
        return None
    turn = payload.get("turn_id")
    try:
        timestamp = _timestamp(record.get("timestamp"))
        if not isinstance(turn, str) or not 0 < len(turn) <= 128 or any(
            character.isspace() or not character.isprintable() for character in turn
        ):
            raise ValueError("invalid turn identifier")
    except (ValueError, OverflowError):
        counts["invalid_turn_markers"] += 1
        return None
    if timestamp > cutoff:
        return None
    return turn, marker, timestamp


def _complete_turns(markers: dict, since: datetime, counts: Counter) -> list[tuple[datetime, str]]:
    complete = []
    for turn, entries in markers.items():
        if not any(timestamp >= since for _, timestamp in entries):
            continue
        phases = [marker for marker, _ in entries]
        counts["duplicate_turn_markers"] += len(phases) - len(set(phases))
        if any(marker.endswith("_aborted") for marker in phases):
            counts["aborted_turns"] += 1
            if "task_complete" in phases:
                counts["conflicting_terminal_turns"] += 1
        elif phases == ["task_started"]:
            counts["in_progress_turns"] += 1
        elif len(entries) != 2 or set(phases) != {"task_started", "task_complete"}:
            counts["incomplete_turns"] += 1
        elif phases[0] != "task_started" or entries[0][1] > entries[1][1]:
            counts["out_of_order_turns"] += 1
        elif entries[0][1] < since:
            counts["crossing_since_turns"] += 1
        else:
            complete.append((entries[1][1], turn))
    return complete


def _read_rollout(
    path: Path, session: str, cwd: str, since: datetime, cutoff: datetime, counts: Counter,
) -> list[tuple[datetime, str]]:
    initial = _regular_file(path)
    local = Counter()
    markers = defaultdict(list)
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not os.path.samestat(initial, before):
            counts["changed_rollouts"] += 1
            return []
        remaining = before.st_size
        first = stream.readline(min(remaining, _MAX_RECORD_BYTES))
        if not first.endswith(b"\n"):
            counts["rollout_identity_mismatches"] += 1
            return []
        identity_issue = _rollout_identity(_read_record(first), session, cwd)
        if identity_issue:
            counts[identity_issue] += 1
            return []
        remaining -= len(first)
        while remaining:
            line = stream.readline(min(remaining, _MAX_RECORD_BYTES))
            remaining -= len(line)
            if not line.endswith(b"\n"):
                local["partial_records"] += 1
                if remaining and len(line) == _MAX_RECORD_BYTES:
                    # Skip the rest of this oversized line without retaining it.
                    while remaining and line and not line.endswith(b"\n"):
                        line = stream.readline(min(remaining, _MAX_RECORD_BYTES))
                        remaining -= len(line)
                    continue
                break
            try:
                record = _read_record(line)
            except (UnicodeError, ValueError, RecursionError):
                local["invalid_records"] += 1
                continue
            if record.get("type") == "session_meta":
                counts["rollout_identity_mismatches"] += 1
                return []
            marker = _turn_marker(record, cutoff, local)
            if marker is not None:
                turn, phase, timestamp = marker
                markers[turn].append((phase, timestamp))
        after = os.fstat(stream.fileno())
    current = _regular_file(path)
    if (
        remaining or not os.path.samestat(before, current) or current.st_size < before.st_size
        or after.st_size < before.st_size
        or (current.st_size == before.st_size and current.st_mtime_ns != before.st_mtime_ns)
    ):
        counts["changed_rollouts"] += 1
        return []
    counts["validated_desktop_rollouts"] += 1
    counts["appended_rollouts"] += current.st_size > before.st_size
    counts.update(local)
    return _complete_turns(markers, since, counts)


def collect_candidates(
    codex_home: Path, roots: set[str], since: datetime, cutoff: datetime,
) -> tuple[list[tuple[str, str]], Counter]:
    rows = _database_rows(codex_home / "state_5.sqlite", roots)
    counts = Counter(dict.fromkeys(_COUNTERS, 0))
    counts["scoped_vscode_threads"] = len(rows)
    identities = Counter(session for session, _, _ in rows)
    candidates = []
    for session, cwd, rollout in rows:
        if identities[session] > 1:
            counts["duplicate_thread_rows"] += 1
            continue
        path = _absolute_path(rollout)
        if path is None or not any(path.is_relative_to(codex_home / base) for base in ("sessions", "archived_sessions")):
            counts["unavailable_rollouts"] += 1
            continue
        match = _ROLLOUT_NAME.fullmatch(path.name)
        if match is None:
            counts["unsupported_rollouts"] += 1
            continue
        if session != match[1] or _scope_key(cwd) not in roots:
            counts["rollout_identity_mismatches"] += 1
            continue
        try:
            completed = _read_rollout(path, session, cwd, since, cutoff, counts)
        except (OSError, ValueError, RuntimeError):
            counts["unavailable_rollouts"] += 1
            continue
        candidates.extend((completed_at, session, turn) for completed_at, turn in completed)

    times = Counter(completed_at for completed_at, _, _ in candidates)
    counts["completion_time_ties"] = sum(total for total in times.values() if total > 1)
    return [(session, turn) for _, session, turn in sorted(candidates)], counts


def run_audit(config: str, home: str, workspaces: list[str], since_value: str) -> dict:
    cutoff = datetime.now(timezone.utc)
    try:
        since = _timestamp(since_value)
    except (ValueError, OverflowError) as exc:
        raise AuditUnavailable("since_requires_iso8601_with_explicit_time_zone") from exc
    if since > cutoff:
        raise AuditUnavailable("since_is_in_the_future")
    codex_home = _direct_path(home)
    project_root, hook_log, roots = _load_scope(config, codex_home, workspaces)
    candidates, counts = collect_candidates(codex_home, roots, since, cutoff)
    comparison = None
    if candidates:
        with tempfile.TemporaryDirectory(prefix="acs-desktop-audit-") as directory:
            csv_path = Path(directory) / "expected.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(("session_id", "turn_id"))
                writer.writerows(candidates)
            comparison = audit_expected_stops(project_root, csv_path, event_log_path=hook_log)
        for field in ("app_provenance", "all_expected_verified", "twenty_expected_verified"):
            comparison.pop(field, None)
        if counts["completion_time_ties"]:
            comparison["receipt_order_matches"] = None
            comparison["unlisted_intervening_receipts"] = None
    return {
        "status": "compared" if candidates else "no_candidates",
        "requested_workspace_roots": len(roots),
        "candidate_completed_turns": len(candidates),
        "desktop_metadata": dict(counts),
        "receipt_comparison": comparison,
        "app_stop_eligibility_verified": False,
        "consecutive_app_stops_verified": False,
        "limitations": [
            "completed_turn_metadata_cannot_prove_stop_hook_eligibility_or_actual_dispatch",
            "exact_workspace_roots_and_plain_non_forked_rollouts_referenced_by_state_database_only",
            "separate_read_only_observations_of_state_database_rollout_prefixes_and_receipts",
            "unlisted_receipts_can_include_other_sources",
        ],
    }


class _AuditParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(2, '{"status":"unavailable","reason":"invalid_arguments"}\n')


def main(argv: list[str] | None = None) -> int:
    parser = _AuditParser(description=__doc__)
    parser.add_argument("--local-config", required=True, help="Absolute path to the restricted local_config.json")
    parser.add_argument("--codex-home", required=True, help="Absolute path to the Codex home")
    parser.add_argument("--workspace", action="append", required=True, help="Absolute configured root, repeatable")
    parser.add_argument("--since", required=True, help="Inclusive ISO 8601 time with an explicit time zone")
    args = parser.parse_args(argv)
    try:
        report = run_audit(args.local_config, args.codex_home, args.workspace, args.since)
    except AuditUnavailable as exc:
        report = {"status": "unavailable", "reason": str(exc)}
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        report = {"status": "unavailable", "reason": "required_metadata_or_receipts_unreadable"}
    print(json.dumps(report, indent=2))
    return 2 if report["status"] == "unavailable" else 0


if __name__ == "__main__":
    raise SystemExit(main())
