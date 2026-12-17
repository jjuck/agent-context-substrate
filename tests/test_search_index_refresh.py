from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import json
import os

import pytest

from agent_context_substrate import codex_integration
from agent_context_substrate.atoms import atom_content_key
from agent_context_substrate.commands.atom_revisions import handle_atom_revisions_command
from agent_context_substrate.commands.wiki_patches import handle_apply_wiki_patch_command
from agent_context_substrate.derived_indexes import (
    TOPIC_MAP_AUTO_ENV,
    refresh_derived_indexes,
    refresh_topic_map,
    topic_map_path,
)
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.search_index import (
    AUTO_REFRESH_ENV,
    fts5_trigram_available,
    index_status,
    recorded_wiki_root,
    refresh_search_index,
    search_index_path,
)

pytestmark = pytest.mark.skipif(not fts5_trigram_available(), reason="SQLite without FTS5 trigram")


def _page(wiki: Path, name: str, body: str) -> Path:
    path = wiki / "20 지식" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: {name}\ncategory: 지식\ntype: concept\nlang: ko\n---\n\n# {name}\n\n{body}\n", encoding="utf-8")
    return path


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    project, wiki = tmp_path / "project", tmp_path / "wiki"
    (project / "data" / "atoms").mkdir(parents=True)
    (project / "data" / "atoms" / "claims.jsonl").write_text(
        json.dumps({"atom_id": "c1", "text": "Workers retry three times", "source_refs": ["packet:p#micro-1"]}) + "\n",
        encoding="utf-8",
    )
    _page(wiki, "hooks.md", "Stop 훅은 설정 화면에서 신뢰해야 실행된다.")
    return project, wiki


def test_refresh_builds_keeps_and_rebuilds(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)

    assert refresh_search_index(project, wiki).status == "rebuilt"
    assert refresh_search_index(project, wiki).status == "fresh"
    assert recorded_wiki_root(project) == wiki.resolve()

    page = _page(wiki, "new.md", "재시도 예산은 다섯 번이다.")
    os.utime(page, ns=(1, 1))
    assert index_status(project, wiki) == "stale"
    # No wiki root given: the one recorded in the index is used.
    result = refresh_search_index(project)
    assert (result.status, result.documents) == ("rebuilt", 3)
    assert index_status(project, wiki) == "fresh"


def test_refresh_without_create_leaves_a_missing_index_missing(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)
    assert refresh_search_index(project, wiki, create=False).status == "missing"
    assert not search_index_path(project).exists()


def test_refresh_can_be_disabled(tmp_path: Path, monkeypatch) -> None:
    project, wiki = _setup(tmp_path)
    monkeypatch.setenv(AUTO_REFRESH_ENV, "off")
    assert refresh_search_index(project, wiki).status == "disabled"
    assert not search_index_path(project).exists()


def test_refresh_reports_errors_instead_of_raising(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)
    (project / "data" / "index").write_text("not a directory", encoding="utf-8")

    result = refresh_search_index(project, wiki)

    assert result.status == "error" and result.detail


def test_wiki_auto_refreshes_index_and_reports_status(tmp_path: Path, monkeypatch) -> None:
    project, wiki = _setup(tmp_path)
    paths = HarnessPaths(project_root=project, home_dir=tmp_path / "home", wiki_root=wiki)
    fake = codex_integration.CodexWikiAutoResult(
        decision=SimpleNamespace(decision="skip", score=0.0),
        decision_path=project / "decision.json",
        patch_json_path=None,
        patch_markdown_path=None,
        apply_result=None,
    )
    monkeypatch.setattr(codex_integration, "_run_codex_wiki_auto_steps", lambda **kwargs: fake)

    result = codex_integration._run_codex_wiki_auto(paths=paths, wiki_root=wiki, packet_id="p")

    assert (result.indexes.search_index.status, result.indexes.topic_map.status) == ("rebuilt", "rebuilt")
    assert index_status(project, wiki) == "fresh"
    assert topic_map_path(project).exists()
    artifact_paths = codex_integration._wiki_auto_artifact_paths(result)
    assert (artifact_paths["search_index_status"], artifact_paths["topic_map_status"]) == ("rebuilt", "rebuilt")


def test_apply_wiki_patch_command_refreshes_only_when_applying(tmp_path: Path, capsys) -> None:
    project, wiki = _setup(tmp_path)
    paths = HarnessPaths(project_root=project, home_dir=tmp_path / "home", wiki_root=wiki)
    applied = SimpleNamespace(dry_run=False, planned_patch_ids=[], applied_patch_ids=["x"], skipped_patch_ids=[])

    def run(apply: bool) -> str:
        args = SimpleNamespace(patch_file=str(tmp_path / "p.json"), wiki_root=str(wiki), apply=apply)
        handle_apply_wiki_patch_command(args=args, paths=paths, apply_wiki_patch_file=lambda **kwargs: applied)
        return capsys.readouterr().out

    assert "search_index=" not in run(apply=False)
    assert "search_index=rebuilt topic_map=rebuilt" in run(apply=True)


def _topic_node_ids(project: Path) -> set[str]:
    return {node["node_id"] for node in json.loads(topic_map_path(project).read_text(encoding="utf-8"))["nodes"]}


def test_topic_map_refresh_rebuilds_with_new_knowledge(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)

    assert refresh_topic_map(project, wiki, create=False).status == "missing"
    assert not topic_map_path(project).exists()
    assert refresh_topic_map(project, wiki).status == "rebuilt"
    assert "wiki_page:20 지식/new.md" not in _topic_node_ids(project)

    _page(wiki, "new.md", "재시도 예산은 다섯 번이다.")
    refresh_search_index(project, wiki)  # records the wiki root used by later refreshes
    assert refresh_derived_indexes(project, create=False).topic_map.status == "rebuilt"

    assert "wiki_page:20 지식/new.md" in _topic_node_ids(project)
    assert topic_map_path(project).with_suffix(".md").exists()
    assert not [p.name for p in topic_map_path(project).parent.iterdir() if p.name.startswith(".tmp-")]


def test_topic_map_refresh_can_be_disabled_and_reports_errors(tmp_path: Path, monkeypatch) -> None:
    project, wiki = _setup(tmp_path)
    monkeypatch.setenv(TOPIC_MAP_AUTO_ENV, "0")
    assert refresh_topic_map(project, wiki).status == "disabled"

    monkeypatch.delenv(TOPIC_MAP_AUTO_ENV)
    (project / "data" / "index").write_text("not a directory", encoding="utf-8")
    result = refresh_topic_map(project, wiki)
    assert result.status == "error" and result.detail


def test_atom_revision_review_refreshes_existing_topic_map(tmp_path: Path, capsys) -> None:
    project, wiki = _setup(tmp_path)
    paths = HarnessPaths(project_root=project, home_dir=tmp_path / "home", wiki_root=wiki)
    refresh_derived_indexes(project, wiki)
    target = atom_content_key("claim", "Workers retry three times")
    base = dict(atom_revision_action="propose", kind="revise", target=target, new_text="Workers retry five times")
    args = SimpleNamespace(**base, evidence=["packet:p#micro-1"], event_time="2026-12-01T09:00:00+00:00", reason="corrected", base_revision=None)
    assert handle_atom_revisions_command(args=args, paths=paths) == 0
    event_id = capsys.readouterr().out.split("event_id=")[1].split()[0]

    review = SimpleNamespace(atom_revision_action="approve", event_id=event_id, note=None, allow_weak_evidence=True)
    assert handle_atom_revisions_command(args=review, paths=paths) == 0

    assert "topic_map=rebuilt" in capsys.readouterr().out
    assert any("revision" in node_id for node_id in _topic_node_ids(project))

