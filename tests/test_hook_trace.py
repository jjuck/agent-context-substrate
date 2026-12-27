from datetime import datetime, timezone
from pathlib import Path
import builtins
import json
import sqlite3

import pytest

import agent_context_substrate.codex_hook as codex_hook
from agent_context_substrate.claude_hook import run_claude_stop_finalize_hook, default_claude_jobs_path
from agent_context_substrate.claude_worker import run_claude_worker
from agent_context_substrate.claude_source import resolve_claude_session
from agent_context_substrate.codex_jobs import CodexJobQueue, encode_rollout_fingerprint
from agent_context_substrate.codex_runtime_config import codex_config_digest
from agent_context_substrate.codex_source import RolloutUnreadableError, _open_rollout_text
from agent_context_substrate.codex_worker import run_codex_worker
from agent_context_substrate.hook_trace import summarize_hook_traces
from agent_context_substrate.ledger import SessionLedger


def write_events(root, events, adapter="codex"):
    path = root / "data/index" / f"{adapter}_hook_events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return path


def event(status, trace_id="trace", **kwargs):
    return {
        "timestamp": "2026-12-21T00:00:00+00:00",
        "hook_event_name": "Stop",
        "status": status,
        "trace_id": trace_id,
        **kwargs,
    }


def test_idle_summary_creates_no_files(tmp_path):
    before = list(tmp_path.iterdir())
    result = summarize_hook_traces(tmp_path)
    assert result["state"] == "idle" and result["warning_count"] == 0
    assert list(tmp_path.iterdir()) == before


def test_missing_codex_thread_is_not_a_retryable_job(tmp_path):
    detail = "ACS Codex enqueue hook failed: 'Codex thread not found: unknown'"
    path = write_events(tmp_path, [
        event("received"),
        event("failed", detail=detail, failure_reason="processing_failed", recovery_possible=True),
    ])
    before = path.read_bytes()
    report = summarize_hook_traces(tmp_path)
    assert report["pre_enqueue_failure_count"] == report["unresolved_count"] == 1
    assert report["traces"][0]["failure_reason"] == "thread_not_found"
    assert report["traces"][0]["recovery_possible"] is False
    assert path.read_bytes() == before


def test_stop_to_real_finalize_subprocess_with_isolated_project(tmp_path, monkeypatch):
    # Control only the launch timing. The worker runs the real finalize subprocess.
    home, plugin, wiki = tmp_path / "home", tmp_path / "plugin", tmp_path / "wiki"
    for folder in (home / "sessions", plugin, wiki):
        folder.mkdir(parents=True)
    config = {
        "project_root": str(tmp_path),
        "codex_home": str(home),
        "wiki_root": str(wiki),
        "trigger_strategy": "hook-enqueue",
        "summary_mode": "heuristic",
        "wiki_auto_mode": "off",
        "worker_idle_grace_seconds": 0,
        "python_path_entries": [str(Path(__file__).resolve().parents[1] / "src")],
    }
    (plugin / "local_config.json").write_text(json.dumps(config), encoding="utf-8")
    session = "00000000-0000-4000-8000-000000000001"
    source = home / "sessions" / f"rollout-{session}.jsonl"
    source.write_text(
        "".join(
            json.dumps({"timestamp": "2026-01-01T00:00:00Z", "payload": {"type": kind, "message": message}}) + "\n"
            for kind, message in [("user_message", "Check the output."), ("agent_message", "The output exists.")]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(codex_hook, "_start_codex_worker", lambda **kwargs: None)
    payload = {"hook_event_name": "Stop", "session_id": session, "cwd": str(tmp_path), "turn_id": "test"}
    for _ in range(2):
        assert codex_hook.run_codex_stop_finalize_hook(payload=payload, plugin_root=plugin) == {"continue": True}
    assert run_codex_worker(plugin_root=plugin, max_jobs=1).completed_count == 1
    summary = summarize_hook_traces(tmp_path)
    assert summary["completed_count"] == 2 and summary["warning_count"] == 0
    assert len({trace["job_id"] for trace in summary["traces"]}) == 1
    assert list((tmp_path / "data/exports/recovery").glob("*.json")) == [
        tmp_path / "data/exports/recovery" / f"{session}.json"
    ]


def test_receipt_without_registration_expires_after_grace(tmp_path):
    write_events(tmp_path, [event("received")])
    now = datetime(2026, 12, 21, tzinfo=timezone.utc).timestamp()
    assert summarize_hook_traces(tmp_path, now=now + 2)["warning_count"] == 0
    summary = summarize_hook_traces(tmp_path, now=now + 301)
    assert summary["unresolved_count"] == 1 and summary["warning_count"] == 1


@pytest.mark.parametrize(
    "error,reason",
    [
        (UnicodeDecodeError("utf8", b"\xff", 0, 1, "decode failed"), "decode_failed"),
        (RolloutUnreadableError("zstd-compressed; install zstandard decoder"), "decoder_missing"),
    ],
)
def test_empty_queue_pre_enqueue_decode_failure_is_visible(tmp_path, monkeypatch, error, reason):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "local_config.json").write_text(
        json.dumps(
            {"project_root": str(tmp_path), "wiki_root": str(tmp_path / "wiki"), "trigger_strategy": "hook-enqueue"}
        ),
        encoding="utf-8",
    )

    def fail(**kwargs):
        raise error

    monkeypatch.setattr(codex_hook, "discover_codex_threads", fail)
    output = codex_hook.run_codex_stop_finalize_hook(
        payload={"hook_event_name": "Stop", "session_id": "test"}, plugin_root=plugin
    )
    summary = summarize_hook_traces(tmp_path)
    assert output["continue"] is True and output["systemMessage"]
    assert not (tmp_path / "data/index/codex_jobs.sqlite3").exists()
    assert summary["pre_enqueue_failure_count"] == 1 and summary["warning_count"] == 1
    assert summary["traces"][0]["failure_reason"] == reason


def test_supersession_chain_keeps_all_receipts_and_final_artifacts(tmp_path):
    queue = CodexJobQueue(tmp_path / "data/index/codex_jobs.sqlite3")
    jobs = [queue.enqueue(thread_id="session", rollout_fingerprint=str(i), config_digest="config") for i in range(20)]
    claimed = queue.claim(worker_id="test", lease_seconds=60)
    recovery = tmp_path / "recovery.json"
    recovery.write_text("{}", encoding="utf-8")
    assert queue.complete(claimed.id, claimed.lease_token, artifacts={"recovery_json_path": str(recovery)})
    write_events(
        tmp_path,
        [
            e
            for i, job in enumerate(jobs)
            for e in (event("received", str(i)), event("enqueued", str(i), job_id=job.id))
        ],
    )
    summary = summarize_hook_traces(tmp_path)
    assert summary["received_count"] == summary["completed_count"] == 20
    assert summary["superseded_completed_count"] == 19 and summary["warning_count"] == 0
    assert summary["traces"][0]["job_chain"] == [j.id for j in jobs]
    assert summary["traces"][0]["artifacts"]["recovery_json_path"] == str(recovery)


def test_mock_completion_without_artifact_is_unresolved(tmp_path):
    write_events(tmp_path, [event("received"), event("finalized")])
    summary = summarize_hook_traces(tmp_path)
    assert summary["completed_count"] == 0 and summary["unresolved_count"] == 1
    assert not summary["traces"][0]["artifact_verified"]


def test_bad_artifacts_and_legacy_missing_transcript_do_not_crash_or_leak(tmp_path):
    queue = CodexJobQueue(default_claude_jobs_path(tmp_path))
    job = queue.enqueue(thread_id="session", rollout_fingerprint="snapshot", config_digest="config")
    job = queue.claim(worker_id="test", lease_seconds=60)
    queue.dead_letter(job.id, job.lease_token, error="KeyError Claude transcript not found: PRIVATE/path")
    with sqlite3.connect(queue.path) as connection:
        connection.execute("UPDATE codex_jobs SET completion_artifacts_json = 'bad'")
    write_events(tmp_path, [event("received"), event("enqueued", job_id=job.id)], adapter="claude")
    summary = summarize_hook_traces(tmp_path, "claude")
    assert summary["warning_count"] >= 1
    assert summary["traces"][0]["failure_reason"] == "transcript_missing"
    assert summary["traces"][0]["recovery_possible"] is False
    assert "PRIVATE" not in json.dumps(summary)


def test_invalid_records_and_legacy_failure_warn(tmp_path):
    path = write_events(
        tmp_path, [{"status": ["bad"]}, event("failed", trace_id="", detail="decoder zstd missing install")]
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write("bad json\n")
    summary = summarize_hook_traces(tmp_path)
    assert summary["warning_count"] == 3 and summary["last_received_at"]


def test_legacy_dead_letter_without_trace_is_diagnosed(tmp_path):
    queue = CodexJobQueue(default_claude_jobs_path(tmp_path))
    queue.enqueue(thread_id="session", rollout_fingerprint="snapshot", config_digest="config")
    job = queue.claim(worker_id="test", lease_seconds=60)
    queue.dead_letter(job.id, job.lease_token, error="Claude transcript not found: PRIVATE/path")
    summary = summarize_hook_traces(tmp_path, "claude")
    assert summary["warning_count"] == 1
    assert summary["diagnostics"][0]["failure_reason"] == "transcript_missing"
    assert "PRIVATE" not in json.dumps(summary)


def test_claude_missing_source_is_a_failure_and_relocated_source_resolves(tmp_path):
    config_path = tmp_path / "config.json"
    home = tmp_path / "claude"
    config_path.write_text(
        json.dumps({"project_root": str(tmp_path), "wiki_root": str(tmp_path / "wiki"), "claude_home": str(home)}),
        encoding="utf-8",
    )
    missing = tmp_path / "missing.jsonl"
    output = run_claude_stop_finalize_hook(
        payload={"hook_event_name": "Stop", "session_id": "session", "transcript_path": str(missing)},
        config_path=config_path,
    )
    assert output["continue"] and output["systemMessage"]
    assert summarize_hook_traces(tmp_path, "claude")["traces"][0]["failure_reason"] == "transcript_missing"
    relocated = home / "projects/new/session.jsonl"
    relocated.parent.mkdir(parents=True)
    relocated.write_text("{}", encoding="utf-8")
    assert (
        resolve_claude_session(session_id="session", transcript_path=missing, claude_home=home).transcript_path
        == relocated
    )


def test_claude_retry_uses_receipt_after_source_deleted_without_running(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_text("{}", encoding="utf-8")
    config = {"project_root": str(tmp_path), "wiki_root": str(tmp_path / "wiki"), "worker_idle_grace_seconds": 0}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    # Runtime loader may add defaults; digest must match the effective worker config.
    from agent_context_substrate.claude_runtime_config import load_claude_runtime_config

    config = load_claude_runtime_config(config_path)
    fingerprint = encode_rollout_fingerprint(
        resolve_claude_session(session_id="session", transcript_path=source).fingerprint
    )
    queue = CodexJobQueue(default_claude_jobs_path(tmp_path))
    job = queue.enqueue(
        thread_id="session",
        rollout_fingerprint=fingerprint,
        config_digest=codex_config_digest(config),
        payload={"transcript_path": str(source), "trace_id": "receipt"},
    )
    recovery = tmp_path / "recovery.json"
    recovery.write_text("{}", encoding="utf-8")
    SessionLedger(tmp_path / "data/index/session_ledger.json").mark_completed(
        session_id="session",
        pipeline="session_finalize",
        artifact_paths={
            "rollout_fingerprint": fingerprint,
            "config_digest": job.config_digest,
            "recovery_json_path": str(recovery),
            "private_query": "SECRET",
        },
    )
    source.unlink()
    calls = []
    result = run_claude_worker(config_path=config_path, command_runner=lambda *args, **kwargs: calls.append(args))
    assert result.completed_count == 1 and calls == []
    stored = queue.get(job.id)
    assert stored.completion_artifacts == {"recovery_json_path": str(recovery)}
    # Duplicate delivery reuses completed job and does not recreate output.
    duplicate = queue.enqueue(thread_id="session", rollout_fingerprint=fingerprint, config_digest=job.config_digest)
    assert duplicate.id == job.id and duplicate.status == "completed"
    assert run_claude_worker(config_path=config_path).claimed_count == 0


def test_zstd_decoder_absence_is_distinct_from_plain_jsonl(tmp_path, monkeypatch):
    plain = tmp_path / "plain.jsonl"
    plain.write_text("{}\n", encoding="utf-8")
    with _open_rollout_text(plain) as handle:
        assert handle.read() == "{}\n"
    compressed = tmp_path / "compressed.jsonl.zst"
    compressed.write_bytes(b"\x28\xb5\x2f\xfd")
    original = builtins.__import__

    def no_decoder(name, *args, **kwargs):
        if name in {"compression", "zstandard"}:
            raise ImportError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_decoder)
    with pytest.raises(RolloutUnreadableError, match="install"):
        _open_rollout_text(compressed)


def test_legacy_scope_exclusion_distinct_from_failed_or_traced_jobs(tmp_path):
    excluded = [{"status": "skipped", "detail": "cwd outside configured project_root",
                 "timestamp": "2026-12-01T00:00:00Z"}] * 20
    write_events(tmp_path, excluded)
    report = summarize_hook_traces(tmp_path)
    assert report["workspace_skip_count"] == report["consecutive_workspace_skips"] == 20
    assert report["pre_enqueue_failure_count"] == report["received_count"] == 0
    assert report["diagnostics"][0]["code"] == "legacy_workspace_exclusion"
    write_events(tmp_path, [*excluded, {"status":"finalized"}])
    resolved = summarize_hook_traces(tmp_path)
    assert resolved["consecutive_workspace_skips"] == resolved["warning_count"] == 0
    write_events(tmp_path, [{"status":"skipped","detail":"cwd outside configured allowed_workspace_roots"}]*20)
    intentional = summarize_hook_traces(tmp_path)
    assert intentional["workspace_skip_count"] == 20 and intentional["warning_count"] == 0
