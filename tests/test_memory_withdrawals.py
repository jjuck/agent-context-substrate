"""Approved withdrawals also apply to project episodes with no atom link."""

from datetime import datetime, timezone
import json

import pytest

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.memory_pointers import import_memory, memory_index
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.search_index import index_status, rebuild_search_index


IMPORTED = datetime(2025, 6, 1, tzinfo=timezone.utc)
PROPOSED = datetime(2025, 6, 2, tzinfo=timezone.utc)
APPROVED = datetime(2025, 6, 3, tzinfo=timezone.utc)
RETIRED = "Jadestone routing uses oldwire."
REPLACEMENT = "Jadestone routing uses newwire."
UNRELATED = "Saffron probe remains enabled."


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture(params=["whole", "split"])
def memory(tmp_path, request):
    split = request.param == "split"
    workspace = tmp_path / "workspace"
    exports = tmp_path / "data/exports/raw/codex"
    wiki = tmp_path / "wiki"
    wiki.mkdir()

    def raw(session, rows, cwd=workspace):
        _write(
            exports / f"{session}.json",
            {
                "session": {"id": session, "source": "codex", "cwd": str(cwd)},
                "messages": [
                    {"id": key, "role": "user", "content": value, "timestamp": time.isoformat()}
                    for key, value, time in rows
                ],
            },
        )

    raw(
        "routing",
        [
            (17, "Routing decision", IMPORTED),
            (42, RETIRED, IMPORTED),
            # ID 42 lies numerically between these endpoints but precedes both in the export.
            (29, "Probe check", IMPORTED),
            (81, UNRELATED, IMPORTED),
            (92, "Quoted recap: Jadestone routing" if split else f"Quoted recap: {RETIRED}", IMPORTED),
            (93, "uses oldwire." if split else "Unrelated note.", IMPORTED),
        ],
    )
    raw("correction", [(42, REPLACEMENT, PROPOSED)])
    raw("foreign", [(42, "Jadestone routing foreign canary", IMPORTED)], cwd=tmp_path / "foreign")
    _write(
        tmp_path / "data/atoms/claims.jsonl",
        {
            "atom_id": "routing-claim",
            "text": RETIRED,
            "session_id": "routing",
            "evidence_message_ids": [42],
            "source_refs": ["codex-thread:routing#messages=42"],
        },
    )
    import_memory(
        tmp_path,
        {
            "project_id": "local",
            "aliases": [str(workspace)],
            "tasks": [
                {"id": "routing", "title": "Jadestone routing", "episodes": ["linked", "unlinked", "copied", "probe"]},
                {"id": "probe", "title": RETIRED, "episodes": ["probe"]},
                {"id": "correction", "title": "Updated transport", "episodes": ["replacement"]},
            ],
            "episodes": [
                {
                    "id": key,
                    "source": "codex",
                    "session_id": session,
                    "start": start,
                    "end": end,
                    "atoms": refs,
                }
                for key, session, start, end, refs in [
                    ("linked", "routing", 17, 42, ["claim:routing-claim"]),
                    ("unlinked", "routing", 17, 42, []),
                    ("copied", "routing", 92, 93 if split else 92, []),
                    ("probe", "routing", 29, 81, []),
                    ("replacement", "correction", 42, 42, []),
                ]
            ],
            "relations": [
                {"type": "depends_on", "source": "routing", "target": "correction", "evidence": "unlinked"},
                {"type": "resolved_by", "source": "routing", "target": "copied", "evidence": "probe"},
            ],
        },
        now=IMPORTED,
    )
    rebuild_search_index(tmp_path, wiki)
    paths = HarnessPaths(project_root=tmp_path, home_dir=tmp_path / "isolated-home")
    event, _ = propose_atom_revision(
        paths=paths,
        kind="revise",
        target="routing-claim",
        new_text=REPLACEMENT,
        evidence_refs=["codex-thread:correction#messages=42"],
        reason="Synthetic correction",
        event_time=PROPOSED.isoformat(),
        now=PROPOSED,
    )
    return paths, event


def _search(root, query, **kwargs):
    return search_knowledge(query, project_root=root, wiki_root=root / "wiki", memory_project="local", **kwargs)


def _open(root, hit_id, **kwargs):
    return expand_hit(hit_id, project_root=root, wiki_root=root / "wiki", memory_project="local", **kwargs)


def _keys(hits):
    return {hit.provenance[0] for hit in hits}


def test_scoped_search_and_saved_hits_obey_approved_withdrawal(tmp_path, memory):
    paths, event = memory
    stages = ("tree", "relations", "episodes")
    query = "Jadestone routing"
    retired = {"episode:linked", "episode:unlinked", "episode:copied"}
    before = _search(tmp_path, query, memory_stage="relations")
    assert _keys(before) == retired | {"episode:probe", "episode:replacement"}

    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=APPROVED)
    # Change an index input to exercise stale-index fallback alongside hybrid and lexical search.
    (tmp_path / "wiki/unscoped.md").write_text("Jadestone routing foreign canary", encoding="utf-8")
    assert index_status(tmp_path, tmp_path / "wiki") == "stale"
    assert _keys(_search(tmp_path, query, memory_stage="relations")) == {"episode:probe"}
    rebuild_search_index(tmp_path, tmp_path / "wiki")
    assert index_status(tmp_path, tmp_path / "wiki") == "fresh"
    for stage in stages:
        for backend in ("hybrid", "lexical"):
            diagnostics = {}
            hits = _search(tmp_path, query, memory_stage=stage, backend=backend, diagnostics=diagnostics)
            expected = {"episode:probe", "episode:replacement"} if stage == "episodes" else {"episode:probe"}
            assert _keys(hits) == expected
            assert any(UNRELATED in hit.snippet for hit in hits)
            assert all(RETIRED not in hit.title and RETIRED not in hit.snippet for hit in hits)
            assert all(diagnostics["unavailable"][key.removeprefix("episode:")] == "withdrawn" for key in retired)

    for hit in before:
        assert _open(tmp_path, hit.hit_id, as_of=PROPOSED.isoformat()).content
        if hit.provenance[0] in retired:
            for ref in (hit.hit_id, hit.provenance[0]):
                detail = _open(tmp_path, ref, revision=1, as_of=APPROVED.isoformat())
                assert detail.metadata["status"] == "withdrawn"
                assert not detail.content
    assert REPLACEMENT in _open(tmp_path, "episode:replacement").content
    assert _keys(_search(tmp_path, "newwire", memory_stage="episodes")) == {"episode:replacement"}
    assert not _search(tmp_path, "foreign canary", memory_stage="episodes")
    assert _keys(_search(tmp_path, query, memory_stage="relations", as_of=PROPOSED.isoformat())) == _keys(before)


def test_raw_only_project_obeys_corrections_without_linked_atoms(tmp_path, memory):
    paths, event = memory
    import_memory(
        tmp_path,
        {
            "project_id": "local",
            "base_revision": 1,
            "aliases": [str(tmp_path / "workspace")],
            "tasks": [{"id": "routing", "title": "Jadestone routing", "episodes": ["unlinked"]}],
            "episodes": [{
                "id": "unlinked", "source": "codex", "session_id": "routing", "start": 17, "end": 42,
                "atoms": [],
            }],
        },
        now=PROPOSED,
    )
    query = "Jadestone routing"
    assert _keys(_search(tmp_path, query, memory_stage="episodes")) == {"episode:unlinked"}
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=APPROVED)
    assert not _search(tmp_path, query, memory_stage="episodes")
    assert not _open(tmp_path, "episode:unlinked").content


def test_scoped_index_keeps_withdrawn_evidence_edges_historical(tmp_path, memory):
    paths, event = memory
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=APPROVED)
    graph = memory_index(tmp_path, "local", rebuild=True)["graph"]
    older = memory_index(tmp_path, "local", as_of=PROPOSED.isoformat())["graph"]

    def statuses(view):
        return {(edge["type"], edge["source"], edge["target"]): edge["metadata"]["status"] for edge in view["edges"]}

    affected = {
        ("references", "task:routing", "episode:unlinked"),
        ("contains_episode", "session:codex:routing", "episode:copied"),
        ("depends_on", "task:routing", "task:correction"),
        ("resolved_by", "task:routing", "episode:copied"),
    }
    current_status, earlier_status = statuses(graph), statuses(older)
    assert all(current_status[edge] == "historical" and earlier_status[edge] == "active" for edge in affected)
    assert current_status["references", "task:routing", "episode:probe"] == "active"
    assert RETIRED not in json.dumps(graph)
    assert RETIRED in json.dumps(older)
