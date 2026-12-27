from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from export_helpers import rewrite_with_same_stamp

from agent_context_substrate import retrieval, retrieval_packets
from agent_context_substrate.finalize_artifacts import FinalizeArtifactOptions, build_finalize_artifacts
from agent_context_substrate.ledger import SessionLedger
from agent_context_substrate.models import ContextPacket
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval_packets import WorkspaceTurns
from agent_context_substrate.session_bundle import SessionBundle, SessionMessage
from agent_context_substrate.workspace_evidence import WorkspaceFilter


_WORKSPACE = "C:/first/Thimble"
_QUERY = "Where is the recovery snapshot?"
_ANSWER = "The recovery snapshot is under the silver archive."


def _session(root: Path, sid: str) -> tuple[Path, ContextPacket]:
    paths = HarnessPaths(project_root=root, wiki_root=root / "wiki")
    paths.ensure_project_dirs()
    raw = paths.exports_dir / "raw" / f"{sid}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    bundle = SessionBundle(
        sid, [
            SessionMessage(1, "user", _QUERY, {"timestamp": "2026-01-01T12:00:00Z"}),
            SessionMessage(2, "assistant", _ANSWER, {"timestamp": "2026-01-01T12:01:00Z"}),
        ], source="codex", title="Task notes", metadata={"cwd": _WORKSPACE},
    )
    raw.write_text(json.dumps(bundle.to_raw_bundle()), encoding="utf-8")
    result = build_finalize_artifacts(
        session_bundle=bundle, raw_export_path=raw, paths=paths,
        options=FinalizeArtifactOptions(session_id=sid, packet_id=sid, macro_context="Task notes"),
    )
    SessionLedger(paths.index_dir / "session_ledger.json").mark_completed(
        session_id=sid, pipeline="session_finalize", artifact_paths={"raw_export_path": str(raw)},
    )
    packet = ContextPacket.from_dict(json.loads(result.packet_json_path.read_text(encoding="utf-8")))
    return raw, packet


def _replace_without_restamping(monkeypatch: pytest.MonkeyPatch, path: Path, previous: str, next_value: str) -> None:
    source = path.read_text(encoding="utf-8")
    assert previous in source
    rewrite_with_same_stamp(monkeypatch, path, source.replace(previous, next_value))


@pytest.mark.parametrize(
    ("previous", "replacement"),
    [
        (_WORKSPACE, "C:/other/Thimble"),
        ("silver archive", "copper archive"),
    ],
)
def test_scoped_search_rejects_a_selected_export_replaced_after_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: str, replacement: str,
) -> None:
    raw, _ = _session(tmp_path, "chosen")
    options = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki", "workspace": _WORKSPACE}
    assert retrieval.search_knowledge(_QUERY, **options)
    rank = retrieval._rank_candidates

    def rank_then_replace(*args, **kwargs):
        hits = rank(*args, **kwargs)
        assert hits
        _replace_without_restamping(monkeypatch, raw, previous, replacement)
        return hits

    monkeypatch.setattr(retrieval, "_rank_candidates", rank_then_replace)
    assert not retrieval.search_knowledge(_QUERY, **options)


def test_scoped_open_rechecks_selected_export_after_accepting_the_packet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw, _ = _session(tmp_path, "chosen")
    options = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki", "workspace": _WORKSPACE}
    hit = retrieval.search_knowledge(_QUERY, **options)[0]
    unchanged = WorkspaceTurns.unchanged

    def replace_then_check(selected, sessions):
        _replace_without_restamping(monkeypatch, raw, _WORKSPACE, "C:/other/Thimble")
        return unchanged(selected, sessions)

    monkeypatch.setattr(WorkspaceTurns, "unchanged", replace_then_check)
    with pytest.raises(ValueError, match="cannot be verified in this workspace"):
        retrieval.expand_hit(hit.hit_id, **options)


def test_snapshot_only_rereads_selected_sessions_and_accepts_archived_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_raw, selected_packet = _session(tmp_path, "chosen")
    _, other_packet = _session(tmp_path, "other")
    with gzip.open(selected_raw.with_suffix(".json.gz"), "wb") as archive:
        archive.write(selected_raw.read_bytes())
    selected_raw.unlink()
    snapshot = WorkspaceTurns(tmp_path, WorkspaceFilter(_WORKSPACE))
    assert snapshot.accepts(selected_packet)
    assert snapshot.accepts(other_packet)
    actual = retrieval_packets.open_artifact
    reread = []

    def track(path):
        reread.append(path)
        return actual(path)

    monkeypatch.setattr(retrieval_packets, "open_artifact", track)
    assert snapshot.unchanged({"chosen"})
    assert reread == [selected_raw]
