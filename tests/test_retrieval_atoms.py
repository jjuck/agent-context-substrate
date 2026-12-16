from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.atoms import atom_content_key
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.topic_map import build_topic_map, export_topic_map

TEXT = "Finalize jobs get a retry budget of three attempts"


def _claim(atom_id: str, text: str, session: str, message: int, *, legacy: bool = False) -> dict:
    row = {
        "atom_id": atom_id,
        "text": text,
        "type": "design_claim",
        "source_refs": [f"packet:{atom_id.split('-claim')[0]}#micro-1", f"codex-thread:{session}#messages={message}"],
        "status": "active",
    }
    if not legacy:
        row.update(
            content_key=atom_content_key("claim", text),
            evidence_message_ids=[message],
            source_kind="user",
        )
    return row


def _setup(tmp_path: Path) -> HarnessPaths:
    paths = HarnessPaths(project_root=tmp_path / "project", home_dir=tmp_path / "home")
    atoms = paths.project_root / "data" / "atoms"
    atoms.mkdir(parents=True)
    rows = [
        _claim("s1-claim-1", TEXT, "s1", 3),
        _claim("s2-claim-1", TEXT.upper() + ".", "s2", 8, legacy=True),  # same statement, older export
        _claim("s3-claim-1", "Workers sleep 60 seconds on lock contention", "s3", 2),
    ]
    (atoms / "claims.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    (atoms / "decisions.jsonl").write_text(
        json.dumps({"atom_id": "s1-decision-1", "text": "Retry budget stays at three", "source_refs": ["x"]}) + "\n",
        encoding="utf-8",
    )
    export_topic_map(
        topic_map=build_topic_map(project_root=paths.project_root, wiki_root=tmp_path / "wiki"),
        project_root=paths.project_root,
    )
    return paths


def _search(paths: HarnessPaths, query: str, **kwargs):
    return search_knowledge(query, project_root=paths.project_root, wiki_root=paths.project_root / "wiki", **kwargs)


def test_same_statement_from_several_sessions_is_one_hit_with_all_evidence(tmp_path: Path) -> None:
    paths = _setup(tmp_path)

    hits = [hit for hit in _search(paths, "retry budget attempts", limit=20) if "claim:s1-claim-1" in hit.provenance]

    assert len(hits) == 1
    hit = hits[0]
    assert hit.source_type == "atom"
    assert hit.provenance[:2] == ["claim:s1-claim-1", "claim:s2-claim-1"]
    assert "codex-thread:s1#messages=3" in hit.provenance
    assert "codex-thread:s2#messages=8" in hit.provenance
    assert "seen 2x" in hit.snippet and "codex-thread:s1#messages=3" in hit.snippet
    # The topic-map node for the same atom is not repeated in knowledge mode.
    assert not any(h.source_type == "topic_map_node" and "claim:" in h.provenance[0] for h in _search(paths, "retry budget attempts", limit=20))


def test_graph_mode_keeps_topic_map_nodes(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    hits = _search(paths, "retry budget attempts", mode="graph", limit=20)
    assert any(hit.provenance[0] == "topic-map-node:claim:s1-claim-1" for hit in hits)
    assert not any(hit.source_type == "atom" for hit in hits)


def test_decisions_are_searchable_atoms(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    hits = _search(paths, "budget stays", limit=5)
    assert hits[0].provenance[0] == "decision:s1-decision-1"


def test_expand_atom_hit_returns_rows_and_evidence(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    hit = next(hit for hit in _search(paths, "retry budget attempts", limit=5) if hit.source_type == "atom")

    detail = expand_hit(hit.hit_id, project_root=paths.project_root, wiki_root=paths.project_root / "wiki")

    assert detail.metadata["atom_ids"] == ["s1-claim-1", "s2-claim-1"]
    assert detail.metadata["source_refs"] == [
        "packet:s1#micro-1", "codex-thread:s1#messages=3", "packet:s2#micro-1", "codex-thread:s2#messages=8",
    ]
    assert detail.metadata["evidence_message_ids"] == [3]
    assert detail.metadata["source_kinds"] == ["unknown", "user"]
    assert TEXT in detail.content


def test_superseded_atoms_drop_out_unless_history_is_requested(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target="s1-claim-1", new_text="Finalize jobs get five attempts",
        evidence_refs=["codex-thread:s4#messages=1"], event_time="2026-12-01T00:00:00+00:00", reason="raised",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved",
                         now=datetime(2026, 12, 2, tzinfo=timezone.utc))

    def atom_ids(**kwargs):
        return {ref for hit in _search(paths, "retry budget attempts", limit=20, **kwargs) for ref in hit.provenance}

    assert "claim:s1-claim-1" not in atom_ids()
    assert "claim:s2-claim-1" not in atom_ids()  # same content_key, superseded together
    assert "claim:s1-claim-1" in atom_ids(include_history=True)
