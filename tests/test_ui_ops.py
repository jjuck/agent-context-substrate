from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from agent_context_substrate.codex_jobs import CodexJobQueue, encode_rollout_fingerprint
from agent_context_substrate.health import read_job_counts
from agent_context_substrate.token_telemetry import TELEMETRY_ENV
from agent_context_substrate.ui_ops import operations


def write_events(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def test_operations_shares_queue_status_hook_warnings_and_usage_semantics(tmp_path, monkeypatch):
    index = tmp_path / "data" / "index"
    queue_path = index / "codex_jobs.sqlite3"
    queue = CodexJobQueue(queue_path)
    for i in range(3):
        queue.enqueue(
            thread_id=f"thread-{i}",
            rollout_fingerprint=encode_rollout_fingerprint({"size": 10, "mtime_ns": 40}),
            config_digest="digested",
            payload={},
        )
    counts = read_job_counts(queue_path)
    write_events(
        index / "codex_hook_events.jsonl",
        [
            {
                "status": "failed",
                "trace_id": "failed",
                "hook_event_name": "Stop",
                "timestamp": "2025-01-01T00:00:00Z",
                "failure_reason": "transcript_missing",
                "detail": "Sensitive conversation text",
            },
            {"status": "finalized", "timestamp": "2025-01-02T00:00:00Z"},
        ],
    )
    telemetry = index / "measured.jsonl"
    monkeypatch.setenv(TELEMETRY_ENV, str(telemetry))
    base = {"schema_version": 1, "provider": "test", "stage": "wiki_judge"}
    write_events(
        telemetry,
        [
            {
                **base,
                "kind": "llm_attempt",
                "model": "priced",
                "input_tokens": 8,
                "cached_input_tokens": 2,
                "output_tokens": 3,
            },
            {**base, "kind": "llm_attempt", "model": "partial", "input_tokens": 6},
            {**base, "kind": "budget_exhausted"},
        ],
    )
    (index / "token_rates.json").write_text(
        '{"currency":"USD","models":{"test/priced":{"input":2,"cached":1,"output":4}}}', encoding="utf-8"
    )

    before = {path: path.read_bytes() for path in index.iterdir()}
    report = operations(tmp_path)
    assert report["pending"] == counts["queued"] == 3
    assert report["retries"] == 0
    assert report["last_success"] == "2025-01-02T00:00:00+00:00"
    assert report["gaps"] == [{"stage": "codex", "reason": "transcript_missing", "time": "2025-01-01T00:00:00+00:00"}]
    priced, partial = (next(row for row in report["usage"] if row["model"] == name) for name in ("priced", "partial"))
    assert (priced["tokens"], priced["missing"], priced["currency"], priced["cost"]) == (11, 0, "USD", 26 / 1_000_000)
    assert (partial["tokens"], partial["missing"], partial["cost"]) == (None, 1, None)
    assert report["budgets"] == ["wiki_judge: 1 budget exhaustion event(s)"]
    assert {path: path.read_bytes() for path in index.iterdir()} == before


def test_active_wal_is_unavailable_without_writing_sidecars(tmp_path):
    index = tmp_path / "data" / "index"
    index.mkdir(parents=True)
    path = index / "codex_jobs.sqlite3"
    write_events(
        index / "codex_hook_events.jsonl",
        [
            {
                "status": "enqueued",
                "trace_id": "queued",
                "hook_event_name": "Stop",
                "timestamp": "2025-01-01T00:00:00Z",
                "job_id": 1,
            },
        ],
    )
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE codex_jobs (id INTEGER PRIMARY KEY, status TEXT)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO codex_jobs VALUES (1, 'retry')")
        writer.commit()
        assert path.with_name(path.name + "-wal").stat().st_size > 0
        before = {file: file.read_bytes() for file in index.iterdir()}
        report = operations(tmp_path)
        assert report["pending"] is None
        assert report["retries"] is None
        assert report["gaps"] == [{"stage": "codex", "reason": "unreadable_queue", "time": None}]
        assert {file: file.read_bytes() for file in index.iterdir()} == before
    assert operations(tmp_path)["pending"] == 1
    assert operations(tmp_path)["retries"] == 1


def test_external_telemetry_and_artifact_paths_are_not_read(tmp_path, monkeypatch):
    root = tmp_path / "project"
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(TELEMETRY_ENV, str(outside))
    log = root / "data" / "index" / "claude_hook_events.jsonl"
    write_events(
        log,
        [
            {
                "status": "finalized",
                "trace_id": "complete",
                "hook_event_name": "Stop",
                "timestamp": "2025-01-01T00:00:00Z",
                "artifacts": {"recovery_json_path": str(outside)},
            },
        ],
    )
    original_open = Path.open

    def watch_open(self, *args, **kwargs):
        assert self != outside
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watch_open)
    result = operations(root)
    assert {gap["reason"] for gap in result["gaps"]} == {"missing_artifact", "unreadable_telemetry"}
    assert str(outside) not in json.dumps(result)


def test_symlinked_hook_log_is_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv(TELEMETRY_ENV, raising=False)
    root = tmp_path / "project"
    index = root / "data" / "index"
    index.mkdir(parents=True)
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"status":"finalized","timestamp":"2025-01-01T00:00:00Z"}\n', encoding="utf-8")
    try:
        (index / "codex_hook_events.jsonl").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are unavailable")
    result = operations(root)
    assert result["last_success"] is None
    assert result["gaps"] == [{"stage": "codex", "reason": "unreadable_log", "time": None}]
