from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
import sqlite3
from uuid import uuid4

import pytest


SCRIPT = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "audit_desktop_stops.py"))
SINCE = "2026-01-01T09:00:10+09:00"


@pytest.fixture
def desktop(tmp_path):
    home, project, previous = (tmp_path / name for name in ("Codex", "Workspace", "Previous"))
    for directory in (home, project, previous):
        directory.mkdir()
    config = tmp_path / "local_config.json"
    config.write_text(json.dumps({
        "workspace_scope": "restricted", "project_root": str(project), "codex_home": str(home),
        "allowed_workspace_roots": [str(previous)],
    }), encoding="utf-8")
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE threads(id TEXT, source TEXT, cwd TEXT, rollout_path TEXT)")
    return home, project, previous, config


def _marker(kind, turn, second):
    return {
        "timestamp": f"2026-01-01T00:00:{second:02}Z", "type": "event_msg",
        "payload": {"type": kind, "turn_id": turn},
    }


def _turn(turn, start, complete):
    return [_marker("task_started", turn, start), _marker("task_complete", turn, complete)]


def _add_rollout(home, workspace, records, *, source="vscode", header=None, filename_id=None, tail=b""):
    session = str(uuid4())
    path = home / "sessions" / "2026" / "01" / "01" / f"rollout-2026-01-01T00-00-01-{filename_id or session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    metadata = {"id": session, "originator": "Codex Desktop", "source": "vscode", "cwd": str(workspace)}
    lines = [{"type": "session_meta", "payload": metadata | (header or {})}, *records]
    path.write_bytes("".join(json.dumps(line) + "\n" for line in lines).encode() + tail)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", (session, source, str(workspace), str(path)))
        db.commit()
    return session, path


def _args(desktop, *roots, since=SINCE):
    home, _, _, config = desktop
    args = ["--codex-home", str(home), "--local-config", str(config), "--since", since]
    for root in roots:
        args.extend(["--workspace", str(root)])
    return args


def _write_receipts(project, completed, extra=()):
    index = project / "data" / "index"
    index.mkdir(parents=True)
    recovery = project / "data" / "exports" / "recovery" / "recovery.json"
    recovery.parent.mkdir(parents=True)
    records = []
    with closing(sqlite3.connect(index / "codex_jobs.sqlite3")) as db:
        db.execute("""CREATE TABLE codex_jobs (
                   id INTEGER, thread_id TEXT, status TEXT, superseded_by_job_id INTEGER,
                   completion_artifacts_json TEXT, payload_json TEXT)""")
        for job, (session, turn) in enumerate(completed, 1):
            trace = f"private-trace-{job}"
            recovery.write_text(json.dumps({
                "session_id": session, "packet_id": "fixture", "task_title": "synthetic task",
                "progress": [], "next_actions": [], "provenance": [],
            }), encoding="utf-8")
            db.execute("INSERT INTO codex_jobs VALUES (?, ?, 'completed', NULL, ?, ?)", (
                job, session, json.dumps({"recovery_json_path": str(recovery)}),
                json.dumps({"turn_id": turn, "trace_id": trace}),
            ))
            records.extend({
                "timestamp": "2026-01-01T00:00:15Z", "hook_event_name": "Stop", "session_id": session,
                "turn_id": turn, "trace_id": trace, "status": status, "job_id": job,
            } for status in ("received", "enqueued", "finalized"))
        db.commit()
    (index / "codex_hook_events.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in [*records, *extra]), encoding="utf-8",
    )


def test_real_comparison_finds_missing_candidate_and_returns_only_aggregates(desktop, capsys, monkeypatch):
    home, project, previous, _ = desktop
    first, _ = _add_rollout(home, project, _turn("private-verified-turn", 10, 11) + [{
        "type": "response_item", "payload": {"type": "message", "content": ["synthetic sensitive dialogue"]},
    }])
    missing, _ = _add_rollout(home, previous, _turn("private-missing-turn", 15, 16))
    _write_receipts(project, [(first, "private-verified-turn")], extra=[{
        "timestamp": "2026-01-01T00:00:15Z", "hook_event_name": "Stop", "session_id": first,
        "turn_id": "replacement-is-not-a-candidate", "trace_id": "private-extra-trace", "status": "received",
    }])
    destinations = []
    run_globals = SCRIPT["run_audit"].__globals__
    actual_audit = run_globals["audit_expected_stops"]

    def audit(project_root, path, **kwargs):
        destinations.append(path)
        return actual_audit(project_root, path, **kwargs)

    monkeypatch.setitem(run_globals, "audit_expected_stops", audit)
    assert SCRIPT["main"](_args(desktop, project, previous)) == 0
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["status"] == "compared"
    assert result["candidate_completed_turns"] == result["receipt_comparison"]["distinct_expectations"] == 2
    assert result["receipt_comparison"]["verified_direct"] == 1
    assert result["receipt_comparison"]["missing"] == 1
    assert result["app_stop_eligibility_verified"] is result["consecutive_app_stops_verified"] is False
    assert "twenty_expected_verified" not in output
    assert all(value not in output for value in (first, missing, str(home), "private-", "synthetic sensitive dialogue"))
    assert len(destinations) == 1 and not destinations[0].parent.exists()


def test_serialized_scope_filters_before_opening_rollouts(desktop, monkeypatch):
    home, project, previous, _ = desktop
    _, valid = _add_rollout(home, project, _turn("keep", 12, 13))
    _, old = _add_rollout(home, previous, _turn("other-root", 14, 15))
    _, child = _add_rollout(home, project / "sub", _turn("child", 16, 17))
    _, cli = _add_rollout(home, project, _turn("cli", 18, 19), source="cli")
    _, background = _add_rollout(home, project, _turn("subagent", 20, 21), source='{"subagent":"spawn"}')
    _, forbidden = _add_rollout(home, project.with_name("WORKSPACE" if os.name != "nt" else "Other"),
                                _turn("outside", 22, 23))
    _, wrong_header = _add_rollout(home, project, _turn("wrong-header", 24, 25), header={"cwd": str(previous)})
    _, wrong_file = _add_rollout(home, project, _turn("wrong-file", 26, 27), filename_id=str(uuid4()))
    _, subagent_meta = _add_rollout(home, project, _turn("subagent-header", 28, 29),
                                    header={"source": {"subagent": "spawn"}})
    _, derived = _add_rollout(home, project, _turn("forked", 30, 31), header={"forked_from_id": "earlier-session"})
    _, wrong_originator = _add_rollout(home, project, _turn("other-originator", 32, 33),
                                      header={"originator": "codex_exec"})
    accesses = set()
    collect_globals = SCRIPT["collect_candidates"].__globals__
    reader = collect_globals["_read_rollout"]

    def read(path, *args):
        accesses.add(path)
        return reader(path, *args)

    monkeypatch.setitem(collect_globals, "_read_rollout", read)
    result = SCRIPT["run_audit"](desktop[-1].as_posix(), str(home), [str(project)], SINCE)
    assert result["candidate_completed_turns"] == 1
    assert result["desktop_metadata"]["rollout_identity_mismatches"] == 2
    assert result["desktop_metadata"]["non_desktop_rollouts"] == 2
    assert result["desktop_metadata"]["derived_rollouts"] == 1
    assert accesses == {valid, wrong_header, subagent_meta, wrong_originator, derived}
    assert not accesses & {old, child, cli, background, forbidden, wrong_file}


def test_window_lifecycle_and_completion_order(desktop):
    home, project, previous, _ = desktop
    second, _ = _add_rollout(home, project, [
        *_turn("crosses", 9, 10), *_turn("old", 4, 7),
        _marker("task_complete", "start-missing", 20), _marker("task_started", "running", 21),
        _marker("task_started", "aborted", 22), _marker("turn_aborted", "aborted", 23),
        *_turn("bad-terminal", 24, 25), _marker("task_aborted", "bad-terminal", 26),
        *_turn("bad-chronology", 28, 27), *_turn("duplicate", 29, 30), _marker("task_complete", "duplicate", 31),
        _marker("task_complete", "reverse-order", 33), _marker("task_started", "reverse-order", 32),
        *_turn("valid-later", 35, 36), _marker("task_started", "broken id", 37),
    ], tail=b'{"incomplete": ')
    first, _ = _add_rollout(home, previous, _turn("valid-earlier", 12, 13))
    scope_key = SCRIPT["_scope_key"]
    pairs, counts = SCRIPT["collect_candidates"](
        home, {scope_key(str(project)), scope_key(str(previous))}, SCRIPT["_timestamp"](SINCE), datetime.now(timezone.utc),
    )
    assert pairs == [(first, "valid-earlier"), (second, "valid-later")]
    assert counts["in_progress_turns"] == counts["crossing_since_turns"] == 1
    assert counts["aborted_turns"] == counts["incomplete_turns"] == counts["out_of_order_turns"] == 2
    assert counts["conflicting_terminal_turns"] == counts["duplicate_turn_markers"] == 1
    assert counts["invalid_turn_markers"] == counts["partial_records"] == 1


def test_same_completion_timestamp_cannot_prove_receipt_order(desktop):
    home, project, _, config = desktop
    session, _ = _add_rollout(home, project, _turn("a", 11, 12) + _turn("b", 11, 12))
    _write_receipts(project, [(session, "a"), (session, "b")])
    result = SCRIPT["run_audit"](str(config), str(home), [str(project)], SINCE)
    assert result["desktop_metadata"]["completion_time_ties"] == 2
    assert result["receipt_comparison"]["verified_completed"] == 2
    assert result["receipt_comparison"]["receipt_order_matches"] is None
    assert result["receipt_comparison"]["unlisted_intervening_receipts"] is None


def test_active_wal_committed_rows_are_visible_without_checkpoint(desktop):
    home, project, _, config = desktop
    state = home / "state_5.sqlite"
    with closing(sqlite3.connect(state)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO threads VALUES ('excluded', 'cli', '', '')")
        writer.commit()
        _add_rollout(home, project, _turn("committed-in-wal", 12, 13))
        assert state.with_name(state.name + "-wal").stat().st_size > 0
        files = [state, state.with_name(state.name + "-wal")]
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in files]
        result = SCRIPT["run_audit"](str(config), str(home), [str(project)], SINCE)
        assert result["candidate_completed_turns"] == 1
        assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in files] == before


def test_append_after_rollout_prefix_snapshot_does_not_extend_window(desktop, monkeypatch):
    home, project, _, config = desktop
    _, path = _add_rollout(home, project, _turn("in-snapshot", 11, 12))
    read_globals = SCRIPT["_read_rollout"].__globals__
    read_record = read_globals["_read_record"]

    def write_after_open(line):
        record = read_record(line)
        if record.get("type") == "session_meta":
            with path.open("ab") as stream:
                stream.write("".join(json.dumps(event) + "\n" for event in _turn("new-append", 13, 14)).encode())
        return record

    monkeypatch.setitem(read_globals, "_read_record", write_after_open)
    result = SCRIPT["run_audit"](str(config), str(home), [str(project)], SINCE)
    assert result["desktop_metadata"]["appended_rollouts"] == 1
    assert result["candidate_completed_turns"] == 1


def test_closed_wal_format_without_sidecars_is_unavailable_without_creating_files(desktop, capsys):
    home, project, _, _ = desktop
    state = home / "state_5.sqlite"
    with closing(sqlite3.connect(state)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = sorted(home.iterdir())
    assert SCRIPT["main"](_args(desktop, project)) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "state_database_wal_sidecars_unavailable"
    assert sorted(home.iterdir()) == before


def test_no_candidates_and_invalid_scope_are_distinct(desktop, capsys):
    home, project, _, config = desktop
    assert SCRIPT["main"](_args(desktop, project)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "no_candidates" and report["receipt_comparison"] is None
    for workspaces, since, reason in (
        ([project / "child"], SINCE, "workspace_must_match_configured_root"),
        ([project.parent], SINCE, "workspace_must_match_configured_root"),
        ([project], "2026-01-01T09:00:10", "since_requires_iso8601_with_explicit_time_zone"),
    ):
        assert SCRIPT["main"](_args(desktop, *workspaces, since=since)) == 2
        assert json.loads(capsys.readouterr().out) == {"status": "unavailable", "reason": reason}
    config.write_text(json.dumps({"workspace_scope": "all", "project_root": str(project)}), encoding="utf-8")
    assert SCRIPT["main"](_args(desktop, project)) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "restricted_local_config_required"
    assert not (home / "state_5.sqlite-wal").exists()


def test_symlink_rollout_is_unavailable(desktop):
    home, project, _, config = desktop
    _, path = _add_rollout(home, project, _turn("redirected", 11, 12))
    outside = home.parent / path.name
    path.rename(outside)
    try:
        path.symlink_to(outside)
    except OSError:
        pytest.skip("Symbolic link creation unavailable")
    result = SCRIPT["run_audit"](str(config), str(home), [str(project)], SINCE)
    assert result["candidate_completed_turns"] == 0
    assert result["desktop_metadata"]["unavailable_rollouts"] == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length path semantics")
def test_windows_verbatim_prefix_and_case_match_exact_scope(desktop):
    home, project, _, config = desktop
    _, path = _add_rollout(home, "\\\\?\\" + str(project).upper(), _turn("windows-alias", 11, 12),
                           header={"cwd": str(project).lower()})
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute("UPDATE threads SET rollout_path=?", ("\\\\?\\" + str(path),))
        db.commit()
    result = SCRIPT["run_audit"](str(config), str(home), [str(project)], SINCE)
    assert result["candidate_completed_turns"] == 1
