from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

import pytest

from agent_context_substrate.codex_integration import run_codex_thread_finalize_pipeline
from agent_context_substrate.codex_source import build_codex_session_bundle
from agent_context_substrate.session_start import find_recent_recovery_brief


SESSION = "fixture-workspace-case"


def _recorded_session(tmp_path, indexed_cwd, rollout_cwd, *, rollout_id=SESSION):
    home = tmp_path / "codex"
    rollouts = home / "sessions"
    rollouts.mkdir(parents=True)
    rollout = rollouts / f"rollout-{SESSION}.jsonl"
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    records = [
        {"type": "session_meta", "payload": {"id": rollout_id, "cwd": rollout_cwd}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Review the fixture settings."}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "Next step: verify the fixture settings."}},
    ]
    rollout.write_text(
        "".join(json.dumps({**record, "timestamp": stamp}) + "\n" for record in records),
        encoding="utf-8",
    )
    state = home / "state_5.sqlite"
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, updated_at TEXT)")
        db.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", (SESSION, str(rollout), indexed_cwd, stamp))
    return home, rollout, state


@pytest.mark.parametrize(("indexed", "original"), [
    ("/srv/project", "/srv/Project"),
    (r"c:\work\project", r"C:\Work\Project"),
    (r"\\server\share\project", r"\\Server\Share\Project"),
    (r"\\?\C:\work\project", r"\\?\C:\Work\Project"),
])
def test_verified_rollout_preserves_original_case(tmp_path, indexed, original):
    home, _, _ = _recorded_session(tmp_path, indexed, original)
    bundle = build_codex_session_bundle(thread_id=SESSION, codex_home=home)
    assert bundle.to_raw_bundle()["session"]["cwd"] == original


@pytest.mark.parametrize(("indexed", "original", "rollout_id"), [
    ("/srv/project", "/unrelated/Project", SESSION),
    ("/srv/project", "/srv/Project", "other-session"),
    ("/srv/project", "srv/Project", SESSION),
    ("/srv/project", "/tmp/../srv/Project", SESSION),
    (r"D:\Work\Project", r"C:\Work\Project", SESSION),
    (r"\\server\other\project", r"\\server\share\Project", SESSION),
    ("/srv/project", r"C:\srv\Project", SESSION),
])
def test_different_or_invalid_rollout_paths_cannot_replace_indexed_workspace(tmp_path, indexed, original, rollout_id):
    home, _, _ = _recorded_session(tmp_path, indexed, original, rollout_id=rollout_id)
    bundle = build_codex_session_bundle(thread_id=SESSION, codex_home=home)
    assert bundle.to_raw_bundle()["session"]["cwd"] == indexed


def test_explicit_rollout_without_index_uses_matching_session_meta(tmp_path):
    _, rollout, _ = _recorded_session(tmp_path, None, "/srv/Project")
    bundle = build_codex_session_bundle(thread_id=SESSION, rollout_path=rollout)
    assert bundle.to_raw_bundle()["session"]["cwd"] == "/srv/Project"


def test_finalize_recovers_only_for_the_original_posix_workspace(tmp_path):
    original, folded = "/srv/Project", "/srv/project"
    home, rollout, state = _recorded_session(tmp_path, folded, original)
    originals = (rollout.read_bytes(), state.read_bytes())
    wiki, project = tmp_path / "wiki", tmp_path / "acs"
    wiki.mkdir()
    finalized = run_codex_thread_finalize_pipeline(
        thread_id=SESSION, codex_home=home, project_root=project, wiki_root=wiki,
        summary_mode="heuristic", wiki_auto_mode="off",
    )
    raw = json.loads(Path(finalized.raw_export_path).read_text(encoding="utf-8"))
    assert raw["session"]["cwd"] == original
    same_workspace = find_recent_recovery_brief(project, cwd=original, exclude_session_id="new-fixture-session")
    assert same_workspace is not None and same_workspace.session_id == SESSION
    assert find_recent_recovery_brief(project, cwd=folded) is None
    assert find_recent_recovery_brief(project, cwd=original, exclude_session_id=SESSION) is None
    assert originals == (rollout.read_bytes(), state.read_bytes())
    assert not list(wiki.iterdir())
