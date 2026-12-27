from __future__ import annotations

import json
from pathlib import Path

import pytest
from export_helpers import rewrite_with_same_stamp

from agent_context_substrate import conversation_index as index
from agent_context_substrate.retrieval_ids import decode_hit_id
from agent_context_substrate.withdrawals import WithdrawnSession


_NORTH = "C:/north/Juniper"
_SOUTH = "C:/south/Juniper"
_QUERY = "archive recovery"


def _exports(
    root: Path, sessions: list[tuple[str, str | None, list[tuple[str, str]]]],
) -> dict[str, Path]:
    raw_dir = root / "data" / "exports" / "raw"
    ledger = root / "data" / "index" / "session_ledger.json"
    raw_dir.mkdir(parents=True)
    ledger.parent.mkdir(parents=True)
    raw_paths = {}
    records = {}
    for day, (session, cwd, turns) in enumerate(sessions, 1):
        raw = raw_dir / f"{session}.json"
        header = {"id": session, "title": "Notes"}
        if cwd is not None:
            header["cwd"] = cwd
        messages = [
            {"id": n, "role": role, "content": text, "timestamp": f"2026-01-{day:02d}T09:00:00Z"}
            for n, (role, text) in enumerate(turns, 1)
        ]
        raw.write_text(json.dumps({"session": header, "messages": messages}), encoding="utf-8")
        raw_paths[session] = raw
        records[session] = {
            "session_id": session,
            "status": "completed",
            "artifact_paths": {"raw_export_path": str(raw)},
        }
    ledger.write_text(json.dumps({"session_finalize": records}), encoding="utf-8")
    return raw_paths


def _move_header(monkeypatch: pytest.MonkeyPatch, path: Path, workspace: str, *, body: str | None = None) -> None:
    """Change the working directory while retaining the export stamp."""
    data = json.loads(path.read_text(encoding="utf-8"))
    data["session"]["cwd"] = workspace
    if body is not None:
        data["messages"][0]["content"] = body
    rewrite_with_same_stamp(monkeypatch, path, json.dumps(data))


def test_exact_scope_keeps_existing_references_and_hides_recorded_paths(tmp_path: Path) -> None:
    _exports(tmp_path, [
        ("wanted", _NORTH, [("assistant", "Archive recovery opens the north copy.")]),
        ("other", _SOUTH, [("assistant", "Archive recovery opens the south copy.")]),
    ])
    original = index.search_conversations(_QUERY, project_root=tmp_path)
    scoped = index.search_conversations(_QUERY, project_root=tmp_path, workspace=Path(r"c:\NORTH\juniper"))

    assert [hit.provenance for hit in scoped] == [["conversation:wanted#passage=0"]]
    original_id = next(hit.hit_id for hit in original if hit.source_path == scoped[0].source_path)
    assert decode_hit_id(scoped[0].hit_id) == {**decode_hit_id(original_id), "workspace_required": True}
    details = index.open_passage("wanted#0", project_root=tmp_path, workspace=_NORTH)
    assert details == index.open_passage("wanted#0", project_root=tmp_path)
    assert "north copy" in details
    assert not any(path in json.dumps(scoped[0].to_dict()) + details for path in (_NORTH, _SOUTH))
    for ref in ("other#0", "missing#0"):
        with pytest.raises(ValueError, match="^Conversation export unavailable; search again$"):
            index.open_passage(ref, project_root=tmp_path, workspace=_NORTH)


def test_missing_and_invalid_scopes_do_not_fall_back(tmp_path: Path) -> None:
    _exports(tmp_path, [
        ("wanted", _NORTH, [("assistant", "Archive recovery has an offline copy.")]),
        ("legacy", None, [("assistant", "Archive recovery has no current result.")]),
    ])
    assert not index.search_conversations(_QUERY, project_root=tmp_path, workspace="C:/missing/Juniper")
    assert len(index.search_conversations(_QUERY, project_root=tmp_path)) == 2
    assert len(index.search_conversations(_QUERY, project_root=tmp_path, workspace=_NORTH)) == 1
    with pytest.raises(ValueError):
        index.search_conversations(_QUERY, project_root=tmp_path, workspace="relative/Juniper")


def test_workspace_filter_applies_before_fts_candidate_limit(tmp_path: Path) -> None:
    _exports(tmp_path, [
        ("wanted", _NORTH, [("assistant", "Archive recovery restores the last known clean snapshot from the baseline.")]),
        ("other", _SOUTH, [("assistant", f"Archive recovery. Archive recovery. Run {n}.") for n in range(85)]),
    ])
    unscoped = index.search_conversations(_QUERY, project_root=tmp_path)
    assert unscoped and not any("baseline" in hit.snippet for hit in unscoped)
    scoped = index.search_conversations(_QUERY, project_root=tmp_path, workspace=_NORTH)
    assert [hit.provenance for hit in scoped] == [["conversation:wanted#passage=0"]]


def test_workspace_filter_applies_before_basename_fallback_limit(tmp_path: Path) -> None:
    _exports(tmp_path, [
        ("wanted", _NORTH, [("assistant", "Using a font alias avoids shipping duplicate installer assets.")]),
        ("other", _SOUTH, [("assistant", f"Using a font alias avoids rebuilding installer assets. Run {n}.")
                           for n in range(85)]),
    ])
    query = "Juniper 설치 파일에서 글꼴을 제외한 이유는 뭐야?"
    unscoped = index.search_conversations(query, project_root=tmp_path)
    assert unscoped and not any("shipping" in hit.snippet for hit in unscoped)
    scoped = index.search_conversations(query, project_root=tmp_path, workspace=_NORTH)
    assert [hit.provenance for hit in scoped] == [["conversation:wanted#passage=0"]]


def test_workspace_filter_rechecks_selected_header_even_if_stamp_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _exports(tmp_path, [
        ("wanted", _NORTH, [("assistant", "Archive recovery uses the full backup.")]),
    ])["wanted"]
    select = index._select_hits

    def select_and_move(*args, **kwargs):
        hits = select(*args, **kwargs)
        _move_header(monkeypatch, raw, _SOUTH)
        return hits

    monkeypatch.setattr(index, "_select_hits", select_and_move)
    assert not index.search_conversations(_QUERY, project_root=tmp_path, workspace=_NORTH)
    with pytest.raises(ValueError, match="^Conversation export unavailable; search again$"):
        index.open_passage("wanted#0", project_root=tmp_path, workspace=_NORTH)
    assert "full backup" in index.open_passage("wanted#0", project_root=tmp_path)


def test_workspace_open_checks_header_from_the_same_read_as_the_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _exports(tmp_path, [
        ("wanted", _NORTH, [("assistant", "Archive recovery uses the offline backup.")]),
    ])["wanted"]
    assert index.search_conversations(_QUERY, project_root=tmp_path, workspace=_NORTH)
    read = index.read_talk_with_header

    def move_then_read(*args, **kwargs):
        _move_header(monkeypatch, raw, _SOUTH)
        return read(*args, **kwargs)

    monkeypatch.setattr(index, "read_talk_with_header", move_then_read)
    with pytest.raises(ValueError, match="^Conversation export unavailable; search again$"):
        index.open_passage("wanted#0", project_root=tmp_path, workspace=_NORTH)


def test_scoped_search_rejects_an_indexed_body_from_a_different_export(tmp_path: Path, monkeypatch) -> None:
    raw = _exports(tmp_path, [
        ("moved", _SOUTH, [("assistant", "Archive recovery recorded south data.")]),
    ])["moved"]
    assert index.search_conversations(_QUERY, project_root=tmp_path)

    # The existing index still stores the south conversation, while the
    # current header would allow this session into a north-only search.
    _move_header(monkeypatch, raw, _NORTH, body="Archive recovery recorded north data.")
    assert index.refresh_conversation_index(tmp_path).updated == 0
    assert not index.search_conversations(_QUERY, project_root=tmp_path, workspace=_NORTH)


def test_workspace_scope_keeps_withdrawal_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _exports(tmp_path, [
        ("wanted", _NORTH, [("assistant", "Archive recovery uses the old backup.")]),
        ("other", _SOUTH, [("assistant", "Archive recovery uses the new backup.")]),
    ])
    assert index.search_conversations(_QUERY, project_root=tmp_path, workspace=_NORTH)
    removed = {"wanted": WithdrawnSession(message_ids=frozenset({1}), texts=(), rows=[])}
    monkeypatch.setattr(index, "withdrawn_sources", lambda *_args, **_kwargs: removed)

    assert not index.search_conversations(_QUERY, project_root=tmp_path, workspace=_NORTH)
    with pytest.raises(ValueError, match="corrected or withdrawn"):
        index.open_passage("wanted#0", project_root=tmp_path, workspace=_NORTH)
    assert "old backup" in index.open_passage(
        "wanted#0", project_root=tmp_path, workspace=_NORTH, include_history=True,
    )
