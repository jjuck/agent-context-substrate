from contextlib import closing
import json
import sqlite3

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.hook_audit import audit_expected_stops


def _event(session, turn, trace, status, job=None):
    return {
        "timestamp": "2026-01-01T00:00:00Z",
        "hook_event_name": "Stop",
        "session_id": session,
        "turn_id": turn,
        "trace_id": trace,
        "status": status,
        "job_id": job,
    }


def _write_events(root, events):
    log = root / "data/index/codex_hook_events.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def _csv(root, *pairs):
    csv = root / "stops.csv"
    csv.write_text("session_id,turn_id\n" + "".join(f"{session},{turn}\n" for session, turn in pairs), encoding="utf-8-sig")
    return csv


def _database(root):
    path = root / "data/index/codex_jobs.sqlite3"
    db = sqlite3.connect(path)
    db.execute(
        """CREATE TABLE codex_jobs (
            id INTEGER PRIMARY KEY, thread_id TEXT, status TEXT,
            superseded_by_job_id INTEGER, completion_artifacts_json TEXT, payload_json TEXT
        )"""
    )
    return db


def _job_payload(turn, trace):
    return json.dumps({"turn_id": turn, "trace_id": trace})


def _recovery(root, session, *, content=None):
    path = root / "data/exports/recovery" / f"{session}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if content is None:
        content = json.dumps({
            "session_id": session, "packet_id": "fixture-packet", "task_title": "Fixture task",
            "progress": [], "next_actions": ["Verify the fixture"], "provenance": [],
        })
    path.write_text(content, encoding="utf-8")
    return path


def _completed(root, db, job, session, turn, trace, *, artifact=True):
    path = root / "data/exports/recovery" / f"{session}.json"
    if artifact:
        _recovery(root, session)
    db.execute(
        "INSERT INTO codex_jobs VALUES (?, ?, 'completed', NULL, ?, ?)",
        (job, session, json.dumps({"recovery_json_path": str(path)}), _job_payload(turn, trace)),
    )


def test_cli_audit_verifies_direct_and_same_session_supersession_without_ids(tmp_path, capsys):
    session, first, second = "private-session", "first-turn", "second-turn"
    _write_events(tmp_path, [
        _event(session, first, "trace-first", "received"),
        _event(session, first, "trace-first", "enqueued", 1),
        _event(session, second, "trace-second", "received"),
        _event(session, second, "trace-second", "enqueued", 2),
        _event(session, second, "trace-second", "finalized", 2),
    ])
    with closing(_database(tmp_path)) as db:
        db.execute("INSERT INTO codex_jobs VALUES (1, ?, 'superseded', 2, '{}', ?)",
                   (session, _job_payload(first, "trace-first")))
        _completed(tmp_path, db, 2, session, second, "trace-second")
        db.commit()
    expected = _csv(tmp_path, (session, first), (session, second))
    args = ["hook-traces", "--project-root", str(tmp_path), "--expected-stops", str(expected)]
    assert main(args) == 0
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["all_expected_verified"] is True
    assert result["twenty_expected_verified"] is False
    assert result["receipt_order_matches"] is True
    assert result["verified_completed"] == 2
    assert result["verified_direct"] == result["verified_superseded"] == 1
    assert result["app_provenance"] == "operator_provided_not_verified"
    assert all(secret not in output for secret in (session, first, second, "trace-first", str(tmp_path)))

    _csv(tmp_path, (session, second), (session, first))
    result = audit_expected_stops(tmp_path, expected)
    assert result["verified_completed"] == 2 and result["receipt_order_matches"] is False
    assert result["all_expected_verified"] is False


def test_missing_failed_repeated_and_conflicting_evidence_cannot_pass(tmp_path):
    s = "session"
    _write_events(tmp_path, [
        _event(s, "absent", "", "finalized"),
        _event(s, "failed", "bad", "received"), _event(s, "failed", "bad", "failed"),
        _event(s, "duplicate", "try-one", "received"), _event(s, "duplicate", "try-two", "received"),
        _event(s, "cross-session", "cross", "received"), _event(s, "cross-session", "cross", "enqueued", 1),
        _event(s, "missing-artifact", "no-art", "received"), _event(s, "missing-artifact", "no-art", "enqueued", 3),
        _event(s, "missing-artifact", "no-art", "finalized", 3),
        _event("other", "wrong-session", "ignore", "received"),
    ])
    with closing(_database(tmp_path)) as db:
        db.execute("INSERT INTO codex_jobs VALUES (1, ?, 'superseded', 2, '{}', ?)",
                   (s, _job_payload("cross-session", "cross")))
        _completed(tmp_path, db, 2, "different-session", "cross-session", "cross")
        _completed(tmp_path, db, 3, s, "missing-artifact", "no-art", artifact=False)
        db.commit()
    turns = ("absent", "failed", "duplicate", "cross-session", "missing-artifact", "wrong-session", "absent")
    result = audit_expected_stops(tmp_path, _csv(tmp_path, *((s, turn) for turn in turns)))
    assert result["missing"] == result["unresolved"] == 2
    assert result["duplicate_expectations"] == result["duplicate_receipts"] == 1
    assert result["ambiguous"] == result["pre_enqueue_failures"] == 1
    assert result["verified_completed"] == 0 and result["all_expected_verified"] is False


def test_audit_active_wal_is_unavailable_and_does_not_touch_sidecars(tmp_path):
    _write_events(tmp_path, [
        _event("session", "turn", "trace", "received"), _event("session", "turn", "trace", "enqueued", 1),
        _event("session", "turn", "trace", "finalized", 1),
    ])
    expected = _csv(tmp_path, ("session", "turn"))
    with closing(_database(tmp_path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        _completed(tmp_path, db, 1, "session", "turn", "trace")
        db.commit()
        index = tmp_path / "data/index"
        before = {path.name: path.read_bytes() for path in index.iterdir()}
        assert before["codex_jobs.sqlite3-wal"]
        result = audit_expected_stops(tmp_path, expected)
        assert result["queue_available"] is False and result["verified_completed"] == 0
        assert {path.name: path.read_bytes() for path in index.iterdir()} == before
    assert audit_expected_stops(tmp_path, expected)["all_expected_verified"] is True


def test_same_enqueued_job_cannot_satisfy_two_distinct_turns(tmp_path):
    events = [
        _event("session", turn, trace, status, job)
        for turn, trace in (("first", "trace-1"), ("second", "trace-2"))
        for status, job in (("received", None), ("enqueued", 1), ("finalized", 1))
    ]
    _write_events(tmp_path, events)
    with closing(_database(tmp_path)) as db:
        _completed(tmp_path, db, 1, "session", "first", "trace-1")
        db.commit()
    result = audit_expected_stops(tmp_path, _csv(tmp_path, ("session", "first"), ("session", "second")))
    assert result["ambiguous"] == 2 and result["verified_completed"] == 0


@pytest.mark.parametrize("payload", [("other-turn", "trace"), ("turn", "other-trace")])
def test_direct_receipt_must_match_original_job_payload(tmp_path, payload):
    _write_events(tmp_path, [
        _event("session", "turn", "trace", "received"), _event("session", "turn", "trace", "enqueued", 1),
        _event("session", "turn", "trace", "finalized", 1),
    ])
    with closing(_database(tmp_path)) as db:
        _completed(tmp_path, db, 1, "session", *payload)
        db.commit()
    result = audit_expected_stops(tmp_path, _csv(tmp_path, ("session", "turn")))
    assert result["ambiguous"] == 1 and result["verified_completed"] == 0


@pytest.mark.parametrize("content", [
    "{}",
    "{invalid",
    '{"session_id":"unrelated","packet_id":"valid-packet","task_title":"Test","progress":[],"next_actions":[],"provenance":[]}',
    '{"session_id":"session","packet_id":"valid-packet","task_title":"Test","progress":42,"next_actions":[],"provenance":[]}',
])
def test_artifact_payload_must_be_a_recovery_brief_for_the_registered_session(tmp_path, content):
    _write_events(tmp_path, [
        _event("session", "turn", "trace", "received"), _event("session", "turn", "trace", "enqueued", 1),
        _event("session", "turn", "trace", "finalized", 1),
    ])
    with closing(_database(tmp_path)) as db:
        _completed(tmp_path, db, 1, "session", "turn", "trace")
        db.commit()
    _recovery(tmp_path, "session", content=content)
    result = audit_expected_stops(tmp_path, _csv(tmp_path, ("session", "turn")))
    assert result["unresolved"] == 1 and result["all_expected_verified"] is False


def test_exact_twenty_order_with_later_recovery_overwrite_and_unlisted_receipt(tmp_path):
    sess = "session"
    events = []
    _write_events(tmp_path, events)
    pairs = []
    with closing(_database(tmp_path)) as db:
        for job in range(1, 21):
            turn, trace = f"turn-{job}", f"trace-{job}"
            pairs.append((sess, turn))
            _completed(tmp_path, db, job, sess, turn, trace)
            events.extend([
                _event(sess, turn, trace, "received"), _event(sess, turn, trace, "enqueued", job),
                _event(sess, turn, trace, "finalized", job),
            ])
            if job == 10:
                events.extend([
                    _event("other-session", "other-turn", "unlisted", "received"),
                    {**_event("hidden", "outside", "ignore", "received"), "workspace_excluded": True},
                ])
        db.commit()
    _write_events(tmp_path, events)
    expected = _csv(tmp_path, *pairs)
    result = audit_expected_stops(tmp_path, expected)
    assert result["twenty_expected_verified"] is True
    assert result["verified_completed"] == 20
    assert result["unlisted_intervening_receipts"] == 1
    assert result["app_provenance"] == "operator_provided_not_verified"
    assert audit_expected_stops(tmp_path, _csv(tmp_path, *pairs[:19]))["twenty_expected_verified"] is False


def test_malformed_expected_csv_fails_without_echoing_identifiers(tmp_path):
    expected = tmp_path / "private.csv"
    expected.write_text("session_id,turn_id\nprivate-session-only\n", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"invalid expected-stops CSV identifiers at line 2") as exc:
        main(["hook-traces", "--project-root", str(tmp_path), "--expected-stops", str(expected)])
    assert "private-session-only" not in str(exc.value)
