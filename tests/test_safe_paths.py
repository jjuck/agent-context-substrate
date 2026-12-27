from __future__ import annotations

from pathlib import Path
import json

import pytest

from agent_context_substrate.context_packet import export_context_packet
from agent_context_substrate.lint import WikiLintReport, export_lint_report
from agent_context_substrate.models import ContextPacket
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.safe_paths import (
    is_safe_project_artifact_path,
    is_safe_wiki_page_path,
    recorded_workspace_path,
    safe_artifact_stem,
    safe_child_path,
    safe_project_artifacts,
    safe_wiki_target_path,
)
from agent_context_substrate.topic_map import TopicMap, export_topic_map
from agent_context_substrate.wiki_evidence import finalized_exports


@pytest.mark.parametrize(("first", "second"), [
    (r"\\?\D:\Work\Arbor", r"d:/work/arbor"),
    (r"\\?\UNC\Server\Share\Design", r"\\server\share\design"),
    ("//?/unc/server/share/team", r"\\server\share\Team"),
])
def test_portable_workspace_identity_ignores_only_windows_spelling(first, second):
    assert recorded_workspace_path(first) == recorded_workspace_path(second) is not None
    assert recorded_workspace_path("/work/Team") != recorded_workspace_path("/work/team")


@pytest.mark.parametrize("path", [
    r"\\?\GLOBALROOT\Device\Projects", r"\\?\C:projects", r"\\.\C:\data", r"\\?\relative",
    r"\\?\C:\data\..\other", r"\\?\C:\data.", "\\\\?\\C:\\data ", r"\\?\C:\data:extra",
    "D:projects", "data/project", "/data/../other", "C:\\projects\\\x00",
])
def test_workspace_identity_rejects_ambiguous_paths(path):
    assert recorded_workspace_path(path) is None


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable on this platform: {exc}")


def test_safe_artifact_stem_rejects_path_like_values() -> None:
    for value in ["../escape", "/tmp/escape", "nested/name", r"nested\\name", "", ".hidden"]:
        with pytest.raises(ValueError):
            safe_artifact_stem(value, label="test id")


def test_safe_child_path_keeps_output_inside_directory(tmp_path: Path) -> None:
    base = tmp_path / "data"
    base.mkdir()
    assert safe_child_path(base, "report-1", ".json").parent == base
    with pytest.raises(ValueError):
        safe_child_path(base, "../escape", ".json")


@pytest.mark.parametrize("redirect", ["data", "data/exports", "data/exports/raw", "data/exports/raw/codex"])
def test_export_directory_link_cannot_admit_an_outside_source(tmp_path: Path, redirect: str) -> None:
    project = tmp_path / "project"
    link = project / redirect
    link.parent.mkdir(parents=True)
    outside = tmp_path / "other"
    outside.mkdir()
    _symlink_or_skip(link, outside, target_is_directory=True)
    folder = project / "data/exports/raw/codex"
    folder.mkdir(parents=True, exist_ok=True)
    sessions = {}
    for session in ("one", "two"):
        source = folder / f"{session}.json"
        source.write_text("{}", encoding="utf-8")
        sessions[session] = {
            "status": "completed", "session_id": session, "artifact_paths": {"raw_export_path": str(source)},
        }
    ledger = project / "data/index/session_ledger.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"session_finalize": sessions}), encoding="utf-8")
    assert not finalized_exports(project)


def test_safe_project_artifact_path_rejects_symlink_escape(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    promotions_dir = project_root / "data" / "promotions"
    promotions_dir.mkdir(parents=True)
    inside = promotions_dir / "packet-1.json"
    inside.write_text("[]", encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text("[]", encoding="utf-8")
    escaping_link = promotions_dir / "linked.json"
    _symlink_or_skip(escaping_link, outside)

    assert is_safe_project_artifact_path(inside, project_root, "data", "promotions") is True
    assert is_safe_project_artifact_path(escaping_link, project_root, "data", "promotions") is False
    candidates = [inside, escaping_link, outside]
    assert list(safe_project_artifacts(candidates, project_root, "data", "promotions")) == [inside]


def test_safe_project_artifact_path_rejects_symlinked_allowed_directory(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    data_dir = project_root / "data"
    data_dir.mkdir(parents=True)
    outside_promotions = tmp_path / "outside-promotions"
    outside_promotions.mkdir()
    outside_artifact = outside_promotions / "packet-1.json"
    outside_artifact.write_text("[]", encoding="utf-8")
    _symlink_or_skip(data_dir / "promotions", outside_promotions, target_is_directory=True)

    assert is_safe_project_artifact_path(outside_artifact, project_root, "data", "promotions") is False


def test_safe_wiki_page_path_rejects_system_hidden_non_markdown_and_escape(tmp_path: Path) -> None:
    wiki_root = tmp_path / "wiki"
    page = wiki_root / "concepts" / "summarization.md"
    page.parent.mkdir(parents=True)
    page.write_text("# Summarization\n", encoding="utf-8")
    hidden = wiki_root / ".hidden" / "page.md"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("# Hidden\n", encoding="utf-8")
    system = wiki_root / "_system" / "secret.md"
    system.parent.mkdir(parents=True)
    system.write_text("# Secret\n", encoding="utf-8")
    non_markdown = wiki_root / "concepts" / "data.json"
    non_markdown.write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    escaping_link = wiki_root / "concepts" / "linked.md"
    _symlink_or_skip(escaping_link, outside)

    assert is_safe_wiki_page_path(page, wiki_root) is True
    assert is_safe_wiki_page_path(hidden, wiki_root) is False
    assert is_safe_wiki_page_path(system, wiki_root) is False
    assert is_safe_wiki_page_path(non_markdown, wiki_root) is False
    assert is_safe_wiki_page_path(outside, wiki_root) is False
    assert is_safe_wiki_page_path(escaping_link, wiki_root) is False


def test_safe_wiki_target_path_rejects_system_hidden_non_markdown_and_escape(tmp_path: Path) -> None:
    wiki_root = tmp_path / "wiki"

    accepted = safe_wiki_target_path(wiki_root=wiki_root, target="concepts/summarization.md")

    assert accepted == (wiki_root / "concepts" / "summarization.md").resolve()
    for target in ["../outside.md", "/tmp/outside.md", "_system/secret.md", "90 보관/old.md", ".hidden/page.md", "concepts/data.json"]:
        assert safe_wiki_target_path(wiki_root=wiki_root, target=target) is None


def test_export_topic_map_rejects_unsafe_report_id(tmp_path: Path) -> None:
    topic_map = TopicMap(schema_version="topic_map_v1", nodes=[], edges=[])
    with pytest.raises(ValueError):
        export_topic_map(topic_map=topic_map, project_root=tmp_path, report_id=str(tmp_path / "escape"))
    assert not (tmp_path / "escape.json").exists()


def test_export_lint_report_rejects_unsafe_report_id(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path / "project")
    report = WikiLintReport(
        wiki_root=str(tmp_path / "wiki"),
        checked_pages=[],
        missing_provenance_pages=[],
        orphan_pages=[],
        pages_missing_from_index=[],
        broken_wikilinks=[],
        micro_summaries_missing_parent_unit=[],
        micro_summaries_with_unknown_parent_unit=[],
        unit_summaries_with_missing_micro_references=[],
        packet_micro_summaries_unreferenced=[],
        packets_missing_raw_pointers=[],
        numeric_slug_pages=[],
        session_id_slug_pages=[],
        generated_summary_only_pages=[],
        multiline_frontmatter_title_pages=[],
        transient_command_title_pages=[],
        smoke_or_test_pages=[],
        session_derived_plan_pages=[],
        excessive_critical_files_pages=[],
        missing_lang_pages=[],
        unsupported_lang_pages=[],
        missing_required_sections_pages=[],
        thin_content_pages=[],
        unexplained_english_terms_pages=[],
        insufficient_related_links_pages=[],
        unregistered_category_pages=[],
    )
    with pytest.raises(ValueError):
        export_lint_report(report, paths, report_id="../escape")


def test_export_context_packet_rejects_unsafe_packet_id(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path / "project")
    packet = ContextPacket(packet_id="../escape", task_title="x", macro_context="x")
    with pytest.raises(ValueError):
        export_context_packet(packet, paths)
