"""Stop receipt correlation and read-only collection diagnostics.

Trace identifiers contain no conversation text. Reading health never opens or creates
an operational queue through CodexJobQueue (which performs schema migrations).
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
import json
import sqlite3
import time


ARTIFACT_PATH_KEYS = frozenset(
    {
        "raw_export_path",
        "packet_json_path",
        "packet_markdown_path",
        "lint_json_path",
        "lint_markdown_path",
        "recovery_json_path",
        "summary_json_path",
        "summary_markdown_path",
    }
)


def filter_artifacts(artifacts: dict[str, Any]) -> dict[str, str]:
    return {
        key: str(value)
        for key, value in artifacts.items()
        if key in ARTIFACT_PATH_KEYS and isinstance(value, str) and value
    }


def event_artifacts(config: dict[str, Any], payload: dict[str, Any], status: str) -> dict[str, Any]:
    if status != "finalized" or not config.get("project_root"):
        return {}
    try:
        path = Path(str(config["project_root"])) / "data" / "index" / "session_ledger.json"
        ledger = json.loads(path.read_text(encoding="utf-8-sig"))
        record = ledger["session_finalize"][str(payload.get("session_id") or "")]
        if record.get("status") == "completed":
            return {"artifacts": filter_artifacts(record["artifact_paths"])}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return {}


def begin_trace(payload: dict[str, Any]) -> dict[str, Any]:
    return {**payload, "trace_id": uuid4().hex}


def trace_event_fields(payload: dict[str, Any], status: str, detail: str) -> dict[str, Any]:
    fields = {key: payload[key] for key in ("trace_id", "job_id", "attempt_count", "source_format") if key in payload}
    if status == "failed" or status == "dead-letter":
        fields.update(classify_failure(detail))
    return fields


def classify_failure(detail: str) -> dict[str, Any]:
    text = detail.lower()
    if "codex thread not found:" in text:
        return {
            "failure_reason": "thread_not_found",
            "recovery_possible": False,
            "recovery_action": (
                "No job was queued. Verify the exact session ID and transcript in the configured Codex home "
                "before recovering that session."
            ),
        }
    if "transcript not found" in text or "session not found" in text:
        return {
            "failure_reason": "transcript_missing",
            "recovery_possible": False,
            "recovery_action": "Restore the transcript or use an existing completion receipt.",
        }
    if "zstd" in text or "zstandard" in text:
        decoder_missing = "install" in text or "decoder" in text or "no module" in text
        return {
            "failure_reason": "decoder_missing" if decoder_missing else "compressed_decode_failed",
            "recovery_possible": True,
            "recovery_action": "Install a zstd decoder and retry."
            if decoder_missing
            else "Restore a valid compressed source and retry.",
        }
    return {
        "failure_reason": "decode_failed" if "decode" in text or "unicode" in text else "processing_failed",
        "recovery_possible": True,
        "recovery_action": "Correct the reported error and retry.",
    }


def read_hook_jobs(path: Path, *, immutable: bool = False) -> dict[int, dict[str, Any]]:
    options = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    connection = sqlite3.connect(path.resolve().as_uri() + options, uri=True)
    with closing(connection):
        connection.row_factory = sqlite3.Row
        available = {row["name"] for row in connection.execute("PRAGMA table_info(codex_jobs)")}
        optional = ("last_error", "attempt_count", "superseded_by_job_id", "completion_artifacts_json", "thread_id")
        columns = ", ".join(["id", "status", *(name for name in optional if name in available)])
        return {row["id"]: dict(row) for row in connection.execute(f"SELECT {columns} FROM codex_jobs")}


def summarize_hook_traces(
    project_root: Path | str,
    adapter: str = "codex",
    *,
    event_log_path: Path | str | None = None,
    now: float | None = None,
    grace_seconds: float = 300.0,
    read_jobs: Callable[[Path], dict[int, dict[str, Any]]] = read_hook_jobs,
    artifact_exists: Callable[[Path], bool] = Path.is_file,
) -> dict[str, Any]:
    if adapter not in {"codex", "claude"}:
        raise ValueError("adapter must be codex or claude")
    timestamp = time.time() if now is None else now
    index = Path(project_root) / "data" / "index"
    path = Path(event_log_path) if event_log_path else index / f"{adapter}_hook_events.jsonl"
    events: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    if path.exists():
        try:
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError("non-object event")
                    if not isinstance(event.get("status", ""), str) or not isinstance(event.get("timestamp", ""), str):
                        raise ValueError("invalid event fields")
                    if event.get("hook_event_name", "Stop") != "Stop":
                        continue
                    events.append(event)
                except (ValueError, TypeError):
                    diagnostics.append({"code": "unreadable_event", "detail": "Hook log contains an invalid record."})
        except (OSError, UnicodeError):
            diagnostics.append({"code": "unreadable_log", "detail": "Hook event log could not be read."})
    jobs: dict[int, dict[str, Any]] = {}
    queue_path = index / f"{adapter}_jobs.sqlite3"
    if queue_path.exists():
        try:
            jobs = read_jobs(queue_path)
        except sqlite3.Error:
            diagnostics.append({"code": "unreadable_queue", "detail": "Job queue could not be read."})

    def latest(statuses: set[str]) -> str | None:
        return max((str(e.get("timestamp") or "") for e in events if e.get("status") in statuses), default=None)

    last_enqueued = latest({"enqueued"})
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        if event.get("trace_id"):
            grouped.setdefault(str(event["trace_id"]), []).append(event)
    traces = []
    for trace_id, records in grouped.items():
        receipt = next((e for e in records if e.get("status") == "received"), records[0])
        # Only Stop traces are tracked; SessionStart diagnostics remain separate.
        if receipt.get("hook_event_name") != "Stop":
            continue
        enqueued = next((e for e in records if e.get("status") == "enqueued"), None)
        job_id = enqueued.get("job_id") if enqueued else None
        current = jobs.get(job_id) if isinstance(job_id, int) else None
        chain = []
        while current is not None and current["id"] not in chain:
            chain.append(current["id"])
            successor = current.get("superseded_by_job_id")
            if not successor:
                break
            current = jobs.get(successor) if isinstance(successor, int) else None
        last = records[-1]
        status = str(current["status"]) if current else str(last.get("status") or "received")
        launch_failure = last.get("status") == "failed" and status == "queued"
        skipped = status == "skipped" or (last.get("status") == "skipped" and status == "completed")
        completed = status in {"completed", "finalized"} and not skipped
        if skipped:
            status = "skipped"
        failed = status in {"failed", "dead_letter", "dead-letter"}
        try:
            age = timestamp - datetime.fromisoformat(str(receipt["timestamp"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, TypeError):
            age = grace_seconds + 1
        failure = (
            classify_failure(str(current.get("last_error") or ""))
            if current and current.get("last_error")
            else {key: last[key] for key in ("failure_reason", "recovery_possible", "recovery_action") if key in last}
        )
        if failed and not current and failure.get("failure_reason") in {None, "processing_failed"}:
            # Older launchers recorded a generic retry, even when there was no job to retry.
            failure = classify_failure(str(last.get("detail") or ""))
        artifacts = last.get("artifacts", {})
        if not isinstance(artifacts, dict):
            artifacts = {}
        if current:
            try:
                artifacts = json.loads(current.get("completion_artifacts_json") or "{}")
                if not isinstance(artifacts, dict):
                    raise ValueError("invalid artifacts")
            except (ValueError, TypeError):
                diagnostics.append(
                    {"code": "unreadable_artifacts", "detail": "Job artifact receipt could not be read."}
                )
                artifacts = {}
        artifacts = filter_artifacts(artifacts)
        try:
            artifact_verified = (
                bool(artifacts.get("recovery_json_path")) and artifact_exists(Path(artifacts["recovery_json_path"]))
            )
        except OSError:
            artifact_verified = False
        completed = completed and artifact_verified
        trace = {
            "trace_id": trace_id,
            "received_at": receipt.get("timestamp"),
            "job_id": job_id,
            "job_chain": chain,
            "final_job_id": chain[-1] if chain else None,
            "status": status,
            "completed": completed,
            "artifact_verified": artifact_verified,
            "superseded": len(chain) > 1,
            "artifacts": artifacts,
            "source_format": (enqueued or last).get("source_format", "unknown"),
            "attempt_count": current.get("attempt_count", 0) if current else 0,
            "pre_enqueue_failure": failed and enqueued is None,
            "unresolved": not completed and not skipped,
            "warning": failed or launch_failure or (not completed and not skipped and age > grace_seconds),
            **failure,
        }
        traces.append(trace)
    # Older hooks never emitted trace IDs. Distinguish a configured exclusion
    # from a processing failure, even if no receipt made it as far as the queue.
    scope_reasons = {"cwd outside configured project_root", "cwd outside configured allowed_workspace_roots"}
    scope_skips = [
        e for e in events if e.get("status") == "skipped" and str(e.get("detail")) in scope_reasons
    ]
    successive_skips = 0
    for event in reversed(events):
        if event.get("status") == "received":
            continue
        if event.get("status") != "skipped" or str(event.get("detail")) not in scope_reasons:
            break
        successive_skips += 1
    if successive_skips >= 20 and scope_skips[-1].get("detail") == "cwd outside configured project_root":
        diagnostics.append({
            "code": "legacy_workspace_exclusion",
            "timestamp": scope_skips[-1].get("timestamp"),
            "detail": "At least 20 consecutive Stops were excluded by the legacy project root guard.",
        })
    legacy_failures = [
        e
        for e in events
        if not e.get("trace_id")
        and e.get("status") == "failed"
        and (not last_enqueued or str(e.get("timestamp") or "") > last_enqueued)
    ]
    for event in legacy_failures:
        diagnostics.append(
            {
                "code": "legacy_hook_failure",
                "timestamp": event.get("timestamp"),
                **classify_failure(str(event.get("detail") or "")),
                "detail": "Hook failure recorded after the last successful registration.",
            }
        )
    linked_jobs = {job_id for trace in traces for job_id in trace["job_chain"]}
    for job_id, job in jobs.items():
        if job_id not in linked_jobs and job.get("status") == "dead_letter":
            diagnostics.append(
                {
                    "code": "terminal_job_failure",
                    "job_id": job_id,
                    "detail": "A job exhausted its retry budget.",
                    **classify_failure(str(job.get("last_error") or "")),
                }
            )
    warnings = sum(bool(t["warning"]) for t in traces) + len(diagnostics)
    return {
        "adapter": adapter,
        "last_received_at": latest({"received"}) or latest({"enqueued", "failed", "skipped"}),
        "last_enqueued_at": last_enqueued,
        "last_success_at": latest({"finalized"}),
        "received_count": len(traces),
        "workspace_skip_count": len(scope_skips),
        "consecutive_workspace_skips": successive_skips,
        "pre_enqueue_failure_count": sum(t["pre_enqueue_failure"] for t in traces) + len(legacy_failures),
        "unresolved_count": sum(t["unresolved"] for t in traces),
        "completed_count": sum(t["completed"] for t in traces),
        "superseded_completed_count": sum(t["completed"] and t["superseded"] for t in traces),
        "warning_count": warnings,
        "state": "warning" if warnings else "processing" if any(t["unresolved"] for t in traces) else "idle",
        "diagnostics": diagnostics,
        "traces": traces,
    }
