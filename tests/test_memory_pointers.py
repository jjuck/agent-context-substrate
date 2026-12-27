"""Read-only evidence checks for #32. All conversations are synthetic."""

from copy import deepcopy
from datetime import datetime, timezone
import gzip
import json

import pytest

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.cli import main
from agent_context_substrate.memory_pointers import import_memory, memory_index
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit
from agent_context_substrate.retrieval_atoms import search_atoms
from agent_context_substrate.retrieval_ids import encode_hit_id


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def day(n):
    return datetime(2026, 1, n, tzinfo=timezone.utc)


def resolve(root, ref, project="acs", **kwargs):
    return expand_hit(ref, project_root=root, wiki_root=root / "wiki", memory_project=project, **kwargs)


@pytest.fixture
def project(tmp_path):
    raw = tmp_path / "data/exports/raw"
    workspace, worktree = str(tmp_path / "work"), str(tmp_path / "branch")
    for session, source, cwd, messages in [
        ("a", "codex", workspace, ["unrelated", "Decoder fix 33ddfcd", "Isolated enqueue succeeded", "private tail"]),
        ("b", "claude-code", worktree, ["Real app validation still pending"]),
    ]:
        path = raw / ("codex" if source == "codex" else "claude") / f"{session}.json"
        write(
            path,
            {
                "session": {"id": session, "source": source, "cwd": cwd},
                "messages": [{"id": 2 * i + 1, "role": "assistant", "content": m} for i, m in enumerate(messages)],
            },
        )
    write(
        tmp_path / "data/atoms/claims.jsonl",
        {"atom_id": "c1", "text": "Decoder fix", "session_id": "a", "evidence_message_ids": [3]},
    )
    return {
        "project_id": "acs",
        "aliases": [workspace, worktree],
        "tasks": [
            {"id": "hook", "topic": "codex", "title": "Stop failure", "episodes": ["test", "app"]},
            {"id": "queue", "title": "Registration", "episodes": ["test"]},
        ],
        "episodes": [
            {"id": "test", "source": "codex", "session_id": "a", "start": 3, "end": 5, "atoms": ["claim:c1"]},
            {"id": "app", "source": "claude-code", "session_id": "b", "start": 1, "end": 1},
        ],
    }


def test_hook_evidence_round_trip_and_read_only_graph(tmp_path, project, capsys):
    spec = tmp_path / "spec.json"
    write(spec, project)
    args = ["memory-index", "--project-id", "acs", "--project-root", str(tmp_path)]
    assert main([*args, "--spec", str(spec)]) == 0
    graph = json.loads(capsys.readouterr().out)
    assert graph["reverse"]["episode:test"] == ["hook", "queue"]
    assert graph["reverse"]["session:claude-code:b"] == ["app"]
    assert len([e for e in graph["graph"]["edges"] if e["source"] == "task:hook"]) == 2
    hit = next(n["metadata"]["hit_id"] for n in graph["graph"]["nodes"] if n["node_id"] == "episode:test")
    assert import_memory(tmp_path, project) == graph
    index = tmp_path / "data/index/memory/acs.json"
    index.unlink()
    assert memory_index(tmp_path, "acs", rebuild=True) == graph
    for path in [index, tmp_path / "data/memory/acs.json"]:
        assert "Isolated enqueue" not in path.read_text(encoding="utf-8")

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == graph
    assert (
        main(
            [
                "expand-hit",
                "--project-root",
                str(tmp_path),
                "--wiki-root",
                str(tmp_path / "wiki"),
                "--memory-project",
                "acs",
                "--hit-id",
                hit,
                "--json",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert [m["content"] for m in json.loads(result["content"])] == [
        "Decoder fix 33ddfcd",
        "Isolated enqueue succeeded",
    ]
    assert "Real app validation still pending" in resolve(tmp_path, "episode:app").content
    assert snapshot() == before


def test_legacy_atom_and_approved_correction(tmp_path, project):
    import_memory(tmp_path, project, now=day(1))
    hit = search_atoms(["decoder"], tmp_path)[0]
    assert expand_hit(hit.hit_id, project_root=tmp_path, wiki_root=tmp_path).metadata["atom_ids"] == ["c1"]
    for ref in ("c1", "claim:c1", hit.hit_id, encode_hit_id({"source_type": "topic_map_node", "node_id": "claim:c1"})):
        assert resolve(tmp_path, ref).metadata["episode_id"] == "test"
    paths = HarnessPaths(project_root=tmp_path)
    proposal, _ = propose_atom_revision(
        paths=paths,
        kind="revise",
        target="c1",
        new_text="Updated conclusion",
        evidence_refs=["codex:a:3"],
        event_time=day(2).isoformat(),
        now=day(2),
        reason="late correction",
    )
    assert resolve(tmp_path, hit.hit_id).content
    review_atom_revision(paths=paths, event_id=proposal.event_id, decision="approved", now=day(3))
    for ref in ("c1", hit.hit_id, "episode:test"):
        blocked = resolve(tmp_path, ref)
        assert blocked.metadata["status"] == "withdrawn" and not blocked.content
        assert resolve(tmp_path, ref, as_of=day(2).isoformat()).content
    assert any(
        e["metadata"]["status"] == "historical" for e in memory_index(tmp_path, "acs", rebuild=True)["graph"]["edges"]
    )


def test_archive_move_change_and_delete(tmp_path, project):
    import_memory(tmp_path, project)
    path = tmp_path / "data/exports/raw/codex/a.json"
    original = path.read_bytes()
    path.with_suffix(".json.gz").write_bytes(gzip.compress(original))
    path.unlink()
    assert resolve(tmp_path, "episode:test").metadata["status"] == "archived"
    changed = json.loads(original)
    changed["messages"][1]["content"] = "Different claim"
    write(path, changed)
    assert resolve(tmp_path, "episode:test").metadata["status"] == "changed"
    assert not resolve(tmp_path, "episode:test").content
    with pytest.raises(ValueError, match="identity"):
        import_memory(tmp_path, project)
    changed["session"]["cwd"] = project["aliases"][0] + "-foreign"
    write(path, changed)
    assert resolve(tmp_path, "episode:test").metadata["status"] == "restricted"
    path.unlink()
    path.with_suffix(".json.gz").unlink()
    assert resolve(tmp_path, "episode:test").metadata["status"] == "missing"


def test_move_storage_and_alias_preserves_identity(tmp_path, project):
    import_memory(tmp_path, project)
    path = tmp_path / "data/exports/raw/codex/a.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["session"]["cwd"] = str(tmp_path / "moved")
    write(path, raw)
    assert not resolve(tmp_path, "episode:test").content
    project["aliases"].append(raw["session"]["cwd"])
    with pytest.raises(ValueError, match="stale"):
        import_memory(tmp_path, project)
    project["base_revision"] = 1
    assert import_memory(tmp_path, project)["revision"] == 2
    new_root = tmp_path / "new-root"
    new_root.mkdir()
    (tmp_path / "data").rename(new_root / "data")
    assert "33ddfcd" in resolve(new_root, "episode:test").content


def test_resegmentation_preserves_history(tmp_path, project):
    import_memory(tmp_path, project, now=day(1))
    old = project["episodes"].pop(0)
    project["episodes"] += [
        dict(old, id="fix", end=3, replaces="test"),
        dict(old, id="check", start=5, atoms=[], replaces="test"),
    ]
    project["tasks"][0]["episodes"] = ["fix", "check", "app"]
    project["tasks"][1]["episodes"] = ["check"]
    project["base_revision"] = 1
    import_memory(tmp_path, project, now=day(3))
    result = resolve(tmp_path, "episode:test")
    assert not result.content and result.metadata["status"] == "ambiguous"
    assert result.metadata["candidates"] == ["check", "fix"]
    assert (
        resolve(tmp_path, "episode:test", revision=1).content
        == resolve(tmp_path, "episode:test", as_of=day(2).isoformat()).content
    )
    assert not resolve(tmp_path, "episode:fix", as_of=day(2).isoformat()).content
    assert resolve(tmp_path, "c1").metadata["episode_id"] == "fix"


def test_scope_and_invalid_links(tmp_path, project):
    import_memory(tmp_path, project)
    bad = deepcopy(project)
    bad["project_id"] = "foreign"
    with pytest.raises(ValueError, match="already owned"):
        import_memory(tmp_path, bad)
    other = str(tmp_path / "other")
    write(
        tmp_path / "data/exports/raw/codex/z.json",
        {
            "session": {"id": "z", "source": "codex", "cwd": other},
            "messages": [{"id": 1, "role": "user", "content": "other project"}],
        },
    )
    import_memory(
        tmp_path,
        {
            "project_id": "foreign",
            "aliases": [other],
            "tasks": [{"id": "hook", "title": "Other", "episodes": ["test"]}],
            "episodes": [{"id": "test", "source": "codex", "session_id": "z", "start": 1, "end": 1}],
        },
    )
    forged = encode_hit_id(
        {"source_type": "episode", "project_id": "foreign", "episode_id": "test", "source_path": "../../bad"}
    )
    assert resolve(tmp_path, forged).metadata["status"] == "restricted"
    assert not resolve(tmp_path, "c1", project="foreign").content
    with pytest.raises(ValueError):
        resolve(tmp_path, "episode:test", project="../acs")
    bad = deepcopy(project)
    bad["episodes"][0]["start"] = 5
    with pytest.raises(ValueError, match="evidence"):
        import_memory(tmp_path, bad)
    bad["episodes"][0]["session_id"] = "../a"
    with pytest.raises(ValueError):
        import_memory(tmp_path, bad)


def test_legacy_default_prefix_requires_unique_source(tmp_path, project):
    write(
        tmp_path / "data/atoms/claims.jsonl",
        {"atom_id": "c1", "text": "old", "source_refs": ["hermes-session:a#messages=3,5"]},
    )
    import_memory(tmp_path, project)
    assert resolve(tmp_path, "c1").content
    write(tmp_path / "data/exports/a.json", {"session": {"id": "a", "source": "telegram"}, "messages": []})
    assert not resolve(tmp_path, "c1").content
    with pytest.raises(ValueError, match="different session or adapter"):
        import_memory(tmp_path, project)


def test_restricted_and_ambiguous_ranges_do_not_disclose_content(tmp_path, project, monkeypatch):
    import_memory(tmp_path, project)
    path = tmp_path / "data/exports/raw/codex/a.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["messages"].append(raw["messages"][1])
    write(path, raw)
    ambiguous = resolve(tmp_path, "episode:test")
    assert ambiguous.metadata["status"] == "ambiguous" and not ambiguous.content

    def deny(_):
        raise PermissionError("denied")

    monkeypatch.setattr("agent_context_substrate.memory_pointers.read_resolved_artifact_text", deny)
    restricted = resolve(tmp_path, "episode:test")
    assert restricted.metadata["status"] == "restricted" and not restricted.content


@pytest.mark.parametrize("source", ["codex", "claude-code"])
def test_summary_and_cache_preserve_adapter_identity(tmp_path, source):
    from agent_context_substrate.summary_pipeline import build_v2_summary_artifacts, SummaryOptions

    raw = {
        "session": {"id": "trace", "source": source, "title": "Test"},
        "messages": [
            {"id": 1, "role": "user", "content": "Check the output."},
            {"id": 3, "role": "assistant", "content": "The output exists."},
        ],
    }
    for _ in range(2):
        artifacts = build_v2_summary_artifacts(
            raw_bundle=raw,
            paths=HarnessPaths(project_root=tmp_path),
            options=SummaryOptions(
                session_id="trace", packet_id="trace", unit_title="Test", goal="Check", summary_cache=True
            ),
        )
        for path in (artifacts.micro_path, artifacts.unit_path):
            provenance = json.loads(path.read_text(encoding="utf-8"))["provenance"]
            assert provenance["source"] == source and provenance["session_id"] == "trace"
