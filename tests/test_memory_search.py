"""End-to-end scoped search, without reading a live workspace."""

from datetime import datetime, timezone
import json

import pytest

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.atoms import atom_content_key
from agent_context_substrate.cli import main
from agent_context_substrate.memory_pointers import expand_memory, import_memory, memory_index
from agent_context_substrate.memory_search import route
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.retrieval_graph import GraphFilter
from agent_context_substrate.search_index import rebuild_search_index


def stamp(day):
    return datetime(2025, 1, day, tzinfo=timezone.utc)


def seed(root):
    raw = root / "data/exports/raw/codex"
    raw.mkdir(parents=True)
    atoms = root / "data/atoms"
    atoms.mkdir()
    records = []
    episodes = []
    tasks = []
    for sid, title, text in [
        ("a", "Engine crash", "LeaseLost failure after restart"),
        ("b", "Validation", "Recovery tested 2025-01-02"),
        ("c", "Earlier plan", "Because contention increases latency"),
        ("d", "Inspection", "ManualMarker only in the raw export"),
        ("x", "Private", "LeaseLost foreign workspace secret"),
    ]:
        workspace = str(root / ("other" if sid == "x" else "workspace"))
        bundle = {
            "session": {"source": "codex", "id": sid, "cwd": workspace},
            "messages": [{"id": 1, "role": "user", "content": text}],
        }
        (raw / f"{sid}.json").write_text(json.dumps(bundle), encoding="utf-8")
        if sid != "d":
            records.append({"atom_id": sid, "session_id": sid, "text": text, "evidence_message_ids": [1]})
        if sid != "x":
            episodes.append(
                {
                    "id": sid,
                    "session_id": sid,
                    "source": "codex",
                    "start": 1,
                    "end": 1,
                    "atoms": [] if sid == "d" else ["claim:" + sid],
                }
            )
            tasks.append({"id": sid, "title": title, "episodes": [sid]})
    (atoms / "claims.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    spec = {
        "project_id": "p",
        "aliases": [str(root / "workspace")],
        "tasks": tasks,
        "episodes": episodes,
        "relations": [
            {"source": "a", "target": "b", "type": "resolved_by"},
            {"source": "a", "target": "c", "type": "depends_on", "evidence": "c"},
            {"source": "c", "target": "a", "type": "continues", "evidence": "a"},
            {"source": "c", "target": "d", "type": "depends_on", "evidence": "d"},
        ],
    }
    return spec


def query(root, text="LeaseLost", **args):
    return search_knowledge(text, project_root=root, wiki_root=root / "wiki", memory_project="p", **args)


def keys(hits):
    return {h.provenance[0] for h in hits}


@pytest.mark.parametrize("stage", ["tree", "relations", "episodes"])
def test_dated_validation_cannot_supply_a_production_approval_date(tmp_path, stage):
    spec = seed(tmp_path)
    import_memory(tmp_path, spec)
    assert not query(
        tmp_path, "What is the approved production launch date for Engine after validation?", memory_stage=stage,
    )


@pytest.mark.parametrize("persist_key", [False, True])
def test_lookup_rechecks_ownership_and_evidence_after_an_earlier_success(tmp_path, persist_key):
    spec = seed(tmp_path)
    atoms = tmp_path / "data/atoms/claims.jsonl"
    if persist_key:
        rows = [json.loads(line) for line in atoms.read_text(encoding="utf-8").splitlines()]
        rows[0]["content_key"] = atom_content_key("claim", rows[0]["text"])
        atoms.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    import_memory(tmp_path, spec)
    rebuild_search_index(tmp_path, tmp_path / "wiki")
    path = tmp_path / "data/exports/raw/codex/a.json"
    original = path.read_text(encoding="utf-8")

    def lookup():
        return query(tmp_path, memory_stage="episodes", backend="hybrid")

    assert "episode:a" in keys(lookup())
    changed = json.loads(original)
    changed["session"]["cwd"] = str(tmp_path / "other")
    path.write_text(json.dumps(changed), encoding="utf-8")
    assert not lookup()
    path.write_text(original, encoding="utf-8")
    assert "episode:a" in keys(lookup())
    path.write_text(original.replace("LeaseLost failure", "LeaseLost unverified"), encoding="utf-8")
    assert not lookup()
    path.write_text(original, encoding="utf-8")
    assert "episode:a" in keys(lookup())
    assert expand_memory(tmp_path, "p", "claim:a").content
    atoms.write_text(atoms.read_text(encoding="utf-8").replace("LeaseLost failure", "LeaseLost revised"), encoding="utf-8")
    assert not lookup()
    assert not expand_memory(tmp_path, "p", "claim:a").content
    if persist_key:
        with pytest.raises(ValueError, match="content key"):
            import_memory(tmp_path, spec)


def test_one_hop_and_filters(tmp_path):
    spec = seed(tmp_path)
    index = import_memory(tmp_path, spec)
    assert index["reverse"]["incoming:episode:b"] == ["task:a"]
    assert keys(query(tmp_path, memory_stage="tree")) == {"episode:a"}
    hits = query(tmp_path)
    assert keys(hits) == {"episode:a", "episode:b", "episode:c"}
    assert len(hits) == 3
    assert any("resolved_by" in str(h.provenance) for h in hits)
    assert keys(query(tmp_path, graph_filter=GraphFilter(direction="in"))) == {"episode:a", "episode:c"}
    assert keys(query(tmp_path, graph_filter=GraphFilter(edge_types=frozenset(["resolved_by"])))) == {
        "episode:a",
        "episode:b",
    }
    for f in [GraphFilter(hub_limit=1), GraphFilter(budget=0)]:
        assert keys(query(tmp_path, graph_filter=f)) == {"episode:a"}
    assert len(query(tmp_path, graph_filter=GraphFilter(budget=1))) == 2
    assert not query(tmp_path, context_chars=2)
    assert not query(tmp_path, context_tokens=10)
    limited = query(tmp_path, context_tokens=850)
    assert limited and len(json.dumps([h.to_dict() for h in limited], ensure_ascii=False, indent=2).encode()) <= 850
    assert not query(tmp_path, "ManualMarker", memory_stage="tree")
    assert keys(query(tmp_path, "ManualMarker", graph_filter=GraphFilter(direction="out"))) == {"episode:d"}


@pytest.mark.parametrize(
    "basis,status,approved",
    [("inferred", "proposed", False), ("inferred", "active", True), ("evidence", "historical", False)],
)
def test_relation_history_and_approval(tmp_path, basis, status, approved):
    spec = seed(tmp_path)
    spec["relations"] = [dict(spec["relations"][0], basis=basis, status=status, approved=approved)]
    import_memory(tmp_path, spec, now=stamp(1))
    assert ("episode:b" in keys(query(tmp_path))) == approved
    spec["base_revision"] = 1
    spec["relations"] = []
    import_memory(tmp_path, spec, now=stamp(2))
    assert keys(query(tmp_path)) == {"episode:a"}
    assert ("episode:b" in keys(query(tmp_path, as_of=stamp(1).isoformat()))) == approved
    assert not query(tmp_path, as_of="2024-01-01T00:00:00Z")


def test_reject_unknown_and_unapproved(tmp_path):
    spec = seed(tmp_path)
    for invalid in [
        {"type": "depends_on", "source": "a", "target": "x", "evidence": "a"},
        {"type": "continues", "source": "a", "target": "c", "basis": "inferred", "status": "active", "evidence": "c"},
        {"type": "depends_on", "source": "a", "target": "c"},
    ]:
        spec["relations"] = [invalid]
        with pytest.raises(ValueError):
            import_memory(tmp_path, spec)


def test_withdrawn_proof_missing_source_and_temporal_read(tmp_path):
    spec = seed(tmp_path)
    import_memory(tmp_path, spec, now=stamp(1))
    paths = HarnessPaths(project_root=tmp_path)
    event, _ = propose_atom_revision(
        paths=paths,
        kind="retract",
        target="b",
        reason="mistake",
        evidence_refs=["codex-thread:b#messages=1"],
        event_time=stamp(2).isoformat(),
        now=stamp(2),
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=stamp(3))
    assert "episode:b" not in keys(query(tmp_path))
    assert "episode:b" in keys(query(tmp_path, as_of=stamp(2).isoformat()))
    assert any(
        e["metadata"]["status"] == "historical"
        for e in memory_index(tmp_path, "p")["graph"]["edges"]
        if e["type"] == "resolved_by"
    )
    (tmp_path / "data/exports/raw/codex/a.json").unlink()
    diag = {}
    assert not query(tmp_path, diagnostics=diag)
    assert diag["unavailable"]["a"] == "missing"


def test_scope_cli_and_expansion(tmp_path, capsys):
    import_memory(tmp_path, seed(tmp_path))
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "other.md").write_text("LeaseLost foreign wiki secret", encoding="utf-8")
    rebuild_search_index(tmp_path, wiki)
    assert (
        main(
            [
                "search-knowledge",
                "--project-root",
                str(tmp_path),
                "--wiki-root",
                str(wiki),
                "--memory-project",
                "p",
                "--query",
                "LeaseLost",
                "--json",
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert "foreign" not in text and "claim:x" not in text
    for hit in json.loads(text):
        detail = expand_hit(hit["hit_id"], project_root=tmp_path, wiki_root=wiki, memory_project="p")
        assert detail.metadata["status"] == "ok"
        assert hit["snippet"] in detail.content
    for mode in ["conversation", "recovery", "graph"]:
        with pytest.raises(ValueError):
            query(tmp_path, mode=mode)
    assert not query(tmp_path, "When is the deployment date?")
    assert route("Why was storage changed?") == "reason"
    assert route("작업 이어서 해줘") == "resume"
    assert route("2025년 기준 설정") == "time"
    assert route("RetryWindowExpired") == "symbol"
