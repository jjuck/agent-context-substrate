from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.retrieval_graph import GraphFilter
from agent_context_substrate.topic_map import build_topic_map, export_topic_map


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _setup(tmp_path: Path) -> HarnessPaths:
    paths = HarnessPaths(project_root=tmp_path / "project", home_dir=tmp_path / "home")
    data = paths.project_root / "data"
    _write_jsonl(data / "atoms" / "claims.jsonl", [
        {"atom_id": "c-old", "text": "Index storage uses JSON files", "source_refs": ["packet:p1#micro-1"]},
        {"atom_id": "c-new", "text": "Index storage uses SQLite FTS5", "source_refs": ["packet:p2#micro-1"],
         "supports": ["c-perf"], "contradicts": ["claim:c-old"]},
        {"atom_id": "c-perf", "text": "Index storage must answer under 50ms", "source_refs": ["packet:p2#micro-2"]},
    ])
    _write_jsonl(data / "atoms" / "decisions.jsonl", [
        {"atom_id": "d-1", "text": "Adopt SQLite for index storage", "source_refs": ["packet:p2#micro-1"],
         "superseded_by": [], "supersedes": ["missing-atom"]},
    ])
    (data / "promotions").mkdir(parents=True)
    (data / "promotions" / "p2.json").write_text(json.dumps([{
        "candidate_id": "p2-candidate-1", "packet_id": "p2", "kind": "wiki_update", "target_page": "20 지식/index.md",
        "evidence": ["claim:c-new"], "status": "applied",
    }]), encoding="utf-8")
    _write_jsonl(data / "wiki_patches" / "applied.jsonl", [
        {"patch_id": "p2-patch-1", "candidate_id": "p2-candidate-1", "target": "20 지식/index.md"},
    ])
    return paths


def _edges(paths: HarnessPaths) -> dict[tuple[str, str, str], dict]:
    topic_map = build_topic_map(project_root=paths.project_root, wiki_root=paths.project_root / "wiki")
    return {(e.source, e.target, e.type): e.metadata for e in topic_map.edges}


def test_typed_edges_carry_basis_and_status(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    edges = _edges(paths)

    assert edges[("claim:c-new", "claim:c-perf", "supports")] == {"basis": "inferred", "status": "active"}
    assert edges[("claim:c-new", "claim:c-old", "contradicts")]["basis"] == "inferred"
    assert edges[("wiki_page:20 지식/index.md", "claim:c-new", "derived_from")]["via"] == "promotion:p2-candidate-1"
    assert edges[("packet:p1", "claim:c-old", "contains_claim")] == {"basis": "evidence", "status": "active"}
    assert not any(key[2] == "supersedes" for key in edges)  # refs to unknown atoms are dropped


def test_approved_revision_adds_evidence_supersedes_and_marks_history(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target="c-old", new_text="Index storage uses SQLite FTS5",
        evidence_refs=["codex-thread:t#messages=4"], event_time="2026-12-01T00:00:00+00:00", reason="switched",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved",
                         now=datetime(2026, 12, 2, tzinfo=timezone.utc))

    topic_map = build_topic_map(project_root=paths.project_root, wiki_root=paths.project_root / "wiki")
    edges = {(e.source, e.target, e.type): e.metadata for e in topic_map.edges}
    nodes = {n.node_id: n.metadata for n in topic_map.nodes}

    supersedes = edges[("claim:c-new", "claim:c-old", "supersedes")]
    assert supersedes["basis"] == "evidence" and supersedes["event_id"] == event.event_id
    assert supersedes["evidence_refs"] == ["codex-thread:t#messages=4"]
    assert supersedes["status"] == "historical"  # touches a superseded atom
    assert nodes["claim:c-old"]["lifecycle_status"] == "superseded"
    assert nodes["claim:c-new"]["lifecycle_status"] == "active"
    assert topic_map.schema_version == "topic_map_v2"


def test_revision_without_existing_atom_gets_a_revision_node(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target="c-perf", new_text="Index storage must answer under 20ms",
        evidence_refs=["codex-thread:t#messages=9"], event_time="2026-12-01T00:00:00+00:00", reason="tighter",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")

    edges = _edges(paths)

    assert (f"claim-revision:{event.event_id}", "claim:c-perf", "supersedes") in edges


def _graph(paths: HarnessPaths, query: str, depth: int = 1, **filter_kwargs) -> set[str]:
    export_topic_map(
        topic_map=build_topic_map(project_root=paths.project_root, wiki_root=paths.project_root / "wiki"),
        project_root=paths.project_root,
    )
    include_history = filter_kwargs.get("include_history", False)
    hits = search_knowledge(
        query, project_root=paths.project_root, wiki_root=paths.project_root / "wiki", mode="graph", graph_depth=depth,
        limit=200, include_history=include_history, as_of=filter_kwargs.get("as_of"), graph_filter=GraphFilter(**filter_kwargs),
    )
    return {hit.provenance[0] for hit in hits}


def test_graph_filters_edge_type_direction_budget_and_hubs(tmp_path: Path) -> None:
    paths = _setup(tmp_path)

    only_support = _graph(paths, "50ms", edge_types=frozenset({"supports"}))
    assert "topic-map-edge:claim:c-new->claim:c-perf:supports" in only_support
    assert not any(":supported_by" in ref for ref in only_support)

    outgoing = _graph(paths, "50ms", direction="out", edge_types=frozenset({"supports"}))
    assert "topic-map-node:claim:c-new" not in outgoing  # c-perf has only an incoming supports edge

    full = _graph(paths, "50ms")
    limited = _graph(paths, "50ms", budget=1)
    assert len(limited) < len(full)

    # Two hops: c-perf -> packet:p2 -> decision:d-1. packet:p2 is a hub (many edges).
    assert "topic-map-node:decision:d-1" in _graph(paths, "50ms", depth=2)
    hub_limited = _graph(paths, "50ms", depth=2, hub_limit=3)  # c-perf has 3 edges, packet:p2 more
    assert "topic-map-node:packet:p2" in hub_limited  # the hub itself is still returned
    assert "topic-map-node:decision:d-1" not in hub_limited  # but not expanded through
    # A seed that is itself a hub is not expanded either.
    assert _graph(paths, "50ms", hub_limit=1) == {"topic-map-node:claim:c-perf"}


def test_historical_edges_need_history_flag(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target="c-old", new_text="Index storage uses SQLite FTS5",
        evidence_refs=["codex-thread:t#messages=4"], event_time="2026-12-01T00:00:00+00:00", reason="switched",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")

    edge = "topic-map-edge:claim:c-new->claim:c-old:supersedes"
    assert edge not in _graph(paths, "supersedes", edge_types=frozenset({"supersedes"}))
    assert edge in _graph(paths, "supersedes", edge_types=frozenset({"supersedes"}), include_history=True)


def test_legacy_v1_topic_map_without_edge_metadata_still_searches(tmp_path: Path) -> None:
    index = tmp_path / "data" / "index"
    index.mkdir(parents=True)
    (index / "topic_map.json").write_text(json.dumps({
        "schema_version": "topic_map_v1",
        "nodes": [{"node_id": "claim:a", "type": "claim", "label": "legacy storage claim"},
                  {"node_id": "packet:p", "type": "packet", "label": "p"}],
        "edges": [{"source": "packet:p", "target": "claim:a", "type": "contains_claim"}],
    }), encoding="utf-8")

    hits = search_knowledge("legacy storage", project_root=tmp_path, wiki_root=tmp_path / "wiki", mode="graph", graph_depth=1)

    assert {"topic-map-node:claim:a", "topic-map-node:packet:p"} <= {hit.provenance[0] for hit in hits}


def _approve(paths: HarnessPaths, target: str, new_text: str, day: int) -> str:
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target=target, new_text=new_text,
        evidence_refs=[f"codex-thread:t#messages={day}"], event_time=f"2026-12-{day:02d}T00:00:00+00:00", reason="r",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved",
                         now=datetime(2026, 12, day, 12, tzinfo=timezone.utc))
    return event.event_id


def test_successive_ledger_only_revisions_chain_and_retire(tmp_path: Path) -> None:
    from agent_context_substrate.atoms import atom_content_key

    paths = _setup(tmp_path)
    first = _approve(paths, "c-perf", "Index storage must answer under 20ms", 3)
    second = _approve(paths, atom_content_key("claim", "Index storage must answer under 20ms"),
                      "Index storage must answer under 10ms", 5)

    topic_map = build_topic_map(project_root=paths.project_root, wiki_root=paths.project_root / "wiki")
    edges = {(e.source, e.target, e.type): e.metadata for e in topic_map.edges}
    nodes = {n.node_id: n.metadata for n in topic_map.nodes}
    b, c = f"claim-revision:{first}", f"claim-revision:{second}"

    assert edges[(b, "claim:c-perf", "supersedes")]["event_id"] == first
    assert edges[(c, b, "supersedes")]["event_id"] == second
    assert nodes[b]["lifecycle_status"] == "superseded"
    assert nodes[c]["lifecycle_status"] == "active"

    found = _graph(paths, "answer under")
    assert f"topic-map-node:{c}" in found
    assert f"topic-map-node:{b}" not in found
    assert f"topic-map-node:{b}" in _graph(paths, "answer under", include_history=True)


def test_ledger_evidence_upgrades_an_inferred_supersedes_edge(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    claims = paths.project_root / "data" / "atoms" / "claims.jsonl"
    rows = [json.loads(line) for line in claims.read_text(encoding="utf-8").splitlines()]
    rows[1]["supersedes"] = ["c-old"]
    _write_jsonl(claims, rows)
    assert _edges(paths)[("claim:c-new", "claim:c-old", "supersedes")]["basis"] == "inferred"

    event_id = _approve(paths, "c-old", "Index storage uses SQLite FTS5", 2)

    edge = _edges(paths)[("claim:c-new", "claim:c-old", "supersedes")]
    assert edge["basis"] == "evidence" and edge["event_id"] == event_id


def test_as_of_follows_edges_of_atoms_active_at_that_time(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    _approve(paths, "c-old", "Index storage uses SQLite FTS5", 10)
    evidence = "topic-map-node:evidence:packet:p1#micro-1"

    assert evidence not in _graph(paths, "JSON files")  # c-old is superseded today
    assert evidence in _graph(paths, "JSON files", as_of="2026-12-05T00:00:00+00:00")


def test_as_of_hides_revisions_approved_after_the_cutoff(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    first = _approve(paths, "c-perf", "Index storage must answer under 20ms", 10)
    revision_node = f"topic-map-node:claim-revision:{first}"
    edge = f"topic-map-edge:claim-revision:{first}->claim:c-perf:supersedes"

    before = _graph(paths, "answer under", as_of="2026-12-05T00:00:00+00:00")
    assert "topic-map-node:claim:c-perf" in before
    assert revision_node not in before and edge not in before
    # Same for an extracted replacement: the ledger edge is not shown before its approval.
    _approve(paths, "c-old", "Index storage uses SQLite FTS5", 12)
    assert "topic-map-edge:claim:c-new->claim:c-old:supersedes" not in _graph(
        paths, "supersedes", edge_types=frozenset({"supersedes"}), as_of="2026-12-11T00:00:00+00:00"
    )
    assert revision_node in _graph(paths, "answer under")


def test_graph_filter_settings_also_drive_final_lifecycle_filter(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    _approve(paths, "c-old", "Index storage uses SQLite FTS5", 10)
    export_topic_map(
        topic_map=build_topic_map(project_root=paths.project_root, wiki_root=paths.project_root / "wiki"),
        project_root=paths.project_root,
    )

    def search(graph_filter: GraphFilter) -> set[str]:
        hits = search_knowledge("JSON files", project_root=paths.project_root, wiki_root=paths.project_root / "wiki",
                                mode="graph", graph_depth=1, limit=200, graph_filter=graph_filter)
        return {hit.provenance[0] for hit in hits}

    assert "topic-map-node:claim:c-old" not in search(GraphFilter())
    assert "topic-map-node:claim:c-old" in search(GraphFilter(include_history=True))
    assert "topic-map-node:claim:c-old" in search(GraphFilter(as_of="2026-12-05T00:00:00+00:00"))


def test_synthetic_node_stays_filtered_after_its_statement_is_extracted(tmp_path: Path) -> None:
    from agent_context_substrate.atoms import atom_content_key

    paths = _setup(tmp_path)
    new_text = "Index storage must answer under 20ms"
    first = _approve(paths, "c-perf", new_text, 3)
    synthetic = f"topic-map-node:claim-revision:{first}"
    assert synthetic in _graph(paths, "under 20ms")  # exports the map with the synthetic node

    claims = paths.project_root / "data" / "atoms" / "claims.jsonl"
    rows = [json.loads(line) for line in claims.read_text(encoding="utf-8").splitlines()]
    rows.append({"atom_id": "c-20", "text": new_text, "source_refs": ["packet:p3#micro-1"],
                 "content_key": atom_content_key("claim", new_text)})
    _write_jsonl(claims, rows)
    retract, _ = propose_atom_revision(
        paths=paths, kind="retract", target="c-20", evidence_refs=["codex-thread:t#messages=11"],
        event_time="2026-12-05T00:00:00+00:00", reason="wrong",
    )
    assert review_atom_revision(paths=paths, event_id=retract.event_id, decision="approved") == "approved"

    # The previously exported map still holds the synthetic node; it must be hidden too.
    hits = search_knowledge("under 20ms", project_root=paths.project_root, wiki_root=paths.project_root / "wiki",
                            mode="graph", graph_depth=1, limit=200)
    found = {hit.provenance[0] for hit in hits}
    assert synthetic not in found
    assert "topic-map-node:claim:c-20" not in _graph(paths, "under 20ms")

