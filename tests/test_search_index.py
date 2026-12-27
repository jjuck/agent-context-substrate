from __future__ import annotations

from pathlib import Path
import json
import os
import sqlite3

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.retrieval_eval import quality_metrics, run_retrieval_eval
from agent_context_substrate.retrieval_types import RetrievalHit
from agent_context_substrate.search_index import (
    SCHEMA_VERSION,
    fts5_trigram_available,
    fuse_rankings,
    index_status,
    query_search_index,
    rebuild_search_index,
    search_index_path,
)

pytestmark = pytest.mark.skipif(not fts5_trigram_available(), reason="SQLite without FTS5 trigram")
CORPUS = Path(__file__).parent / "fixtures" / "retrieval_eval"


def _page(wiki: Path, name: str, title: str, body: str) -> Path:
    path = wiki / "20 지식" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntitle: {title}\ncategory: 지식\ntype: concept\nlang: ko\n---\n\n# {title}\n\n{body}\n", encoding="utf-8")
    return path


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    project, wiki = tmp_path / "project", tmp_path / "wiki"
    (project / "data" / "atoms").mkdir(parents=True)
    _page(wiki, "hooks.md", "훅 신뢰", "Stop 훅은 설정 화면에서 신뢰해야 실행된다.")
    (project / "data" / "atoms" / "claims.jsonl").write_text(
        json.dumps({"atom_id": "p-claim-1", "text": "Workers retry three times", "source_refs": ["packet:p#micro-1"]}) + "\n",
        encoding="utf-8",
    )
    return project, wiki


def test_rebuild_writes_versioned_index_atomically(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)
    assert index_status(project, wiki) == "missing"

    stats = rebuild_search_index(project, wiki)

    assert stats.documents == 2
    assert index_status(project, wiki) == "fresh"
    assert [p.name for p in search_index_path(project).parent.iterdir()] == ["search.sqlite"]  # no temp left
    with sqlite3.connect(search_index_path(project)) as connection:
        assert dict(connection.execute("SELECT key, value FROM meta"))["schema_version"] == str(SCHEMA_VERSION)


def test_trigram_matches_korean_inside_inflected_words(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)
    rebuild_search_index(project, wiki)

    rankings = query_search_index(project, ["신뢰해"])  # substring of 신뢰해야

    assert rankings[0][0].provenance == ["wiki:20 지식/hooks.md"]


def test_rank_only_search_keeps_fusion_order_without_loading_previews(tmp_path):
    project, wiki = _setup(tmp_path)
    _page(wiki, "extra.md", "Workers", "Workers retry three times")
    rebuild_search_index(project, wiki)
    terms = ["Workers", "retry", "신뢰해"]
    full = query_search_index(project, terms)
    ranked = query_search_index(project, terms, rank_only=True)

    def identities(hits):
        return [(h.hit_id, h.title, h.provenance, h.score) for h in hits]

    assert {h.source_type for row in ranked for h in row} == {"wiki", "atom"}
    assert [identities(row) for row in ranked] == [identities(row) for row in full]
    assert identities(fuse_rankings(ranked)) == identities(fuse_rankings(full))
    assert all(h.snippet and h.search_text for row in full for h in row)
    assert all(not h.snippet and h.search_text is None for row in ranked for h in row)


def test_stale_or_old_index_is_ignored(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)
    rebuild_search_index(project, wiki)
    page = _page(wiki, "new.md", "새 페이지", "재시도 예산은 다섯 번이다.")
    os.utime(page, ns=(1, 1))
    assert index_status(project, wiki) == "stale"

    hits = search_knowledge("재시도 예산", project_root=project, wiki_root=wiki, backend="hybrid")
    assert hits and hits[0].provenance == ["wiki:20 지식/new.md"]  # lexical fallback still finds it

    with sqlite3.connect(search_index_path(project)) as connection:
        connection.execute("UPDATE meta SET value = '0' WHERE key = 'schema_version'")
    assert index_status(project, wiki) == "incompatible"


def test_index_only_hits_are_expandable(tmp_path: Path) -> None:
    project, wiki = _setup(tmp_path)
    rebuild_search_index(project, wiki)

    hits = search_knowledge("workers retrying", project_root=project, wiki_root=wiki, backend="hybrid")

    atom = next(hit for hit in hits if hit.source_type == "atom")
    detail = expand_hit(atom.hit_id, project_root=project, wiki_root=wiki)
    assert detail.metadata["atom_ids"] == ["p-claim-1"]


def test_fusion_rewards_agreement_and_keeps_first_hit_object() -> None:
    def hit(key: str, snippet: str) -> RetrievalHit:
        return RetrievalHit(hit_id=key, source_type="wiki", source_path=key, title=key, snippet=snippet, score=0, provenance=[key])

    fused = fuse_rankings([[hit("a", "lexical"), hit("b", "lexical")], [hit("b", "index"), hit("c", "index")]])

    assert [h.provenance[0] for h in fused] == ["b", "a", "c"]
    assert fused[0].snippet == "lexical"


def test_fixture_corpus_hybrid_ranking_regression() -> None:
    hybrid = quality_metrics(run_retrieval_eval(CORPUS, repeats=1, backend="hybrid"))
    lexical = json.loads((CORPUS / "baseline.lexical.json").read_text(encoding="utf-8"))

    baseline = json.loads((CORPUS / "baseline.hybrid.json").read_text(encoding="utf-8"))
    assert hybrid == {**baseline, "ranking/mrr": 1.0, "mrr": 0.8667}
    assert hybrid["mrr"] > lexical["mrr"]
    assert all(hybrid[key] >= value for key, value in lexical.items() if "forbidden" not in key)


def test_cli_rebuild_and_status(tmp_path: Path, capsys) -> None:
    project, wiki = _setup(tmp_path)
    args = ["rebuild-search-index", "--project-root", str(project), "--wiki-root", str(wiki)]

    assert main([*args, "--status"]) == 0
    assert "status=missing" in capsys.readouterr().out
    assert main(args) == 0
    assert "documents=2" in capsys.readouterr().out
    assert main([*args, "--status"]) == 0
    assert "status=fresh" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["project#1", "a&b=c #2", "100% 프로젝트"])
def test_index_paths_with_uri_reserved_characters(tmp_path: Path, name: str) -> None:
    project, wiki = _setup(tmp_path / name)
    rebuild_search_index(project, wiki)

    assert index_status(project, wiki) == "fresh"
    assert query_search_index(project, ["신뢰해"])[0][0].provenance == ["wiki:20 지식/hooks.md"]

