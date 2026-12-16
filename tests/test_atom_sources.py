from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import json
import sqlite3

from agent_context_substrate.atom_sources import load_message_roles
from agent_context_substrate.models import RawSessionReference
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.summarizer import build_micro_summary_v2


def _micro(session_id: str, *, source: str | None = None):
    micro = build_micro_summary_v2(
        raw_bundle={
            "session": {"id": session_id, "source": source or "telegram", "title": "t"},
            "messages": [
                {"id": 1, "role": "user", "content": "Pick SQLite"},
                {"id": 2, "role": "assistant", "content": "Done.\n- SQLite chosen"},
            ],
        },
        micro_id="micro-1",
    )
    if source is None:
        return micro
    provenance = RawSessionReference(
        session_id=session_id, message_ids=[1, 2], source=source, started_at=None, ended_at=None, title=None
    )
    return replace(micro, provenance=provenance)


def test_roles_come_from_exported_codex_and_claude_bundles(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path / "project", home_dir=tmp_path / "home")
    for directory, session_id in (("codex", "thread-1"), ("claude", "claude-1")):
        raw = paths.project_root / "data" / "exports" / "raw" / directory / f"{session_id}.json"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_text(
            json.dumps({"messages": [{"id": 1, "role": "user"}, {"id": 2, "role": "assistant"}]}),
            encoding="utf-8",
        )

    roles = load_message_roles(
        paths=paths,
        micro_summaries=[_micro("thread-1", source="codex"), _micro("claude-1", source="claude-code")],
    )

    assert roles == {"thread-1": {1: "user", 2: "assistant"}, "claude-1": {1: "user", 2: "assistant"}}


def test_roles_come_from_hermes_state_db_and_missing_sources_are_skipped(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path / "project", home_dir=tmp_path / "home")
    paths.state_db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(paths.state_db_path) as connection:
        connection.execute("CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT, content TEXT)")
        connection.executemany(
            "INSERT INTO messages VALUES (?, ?, ?, ?)",
            [(1, "hermes-1", "user", "a"), (2, "hermes-1", "tool", "b"), (3, "other", "user", "c")],
        )

    roles = load_message_roles(
        paths=paths,
        micro_summaries=[_micro("hermes-1"), _micro("thread-missing", source="codex")],
    )

    assert roles == {"hermes-1": {1: "user", 2: "tool"}}
