from __future__ import annotations

from pathlib import Path
import argparse
import json

import pytest

from agent_context_substrate.query_expansion import (
    CachedQueryExpander,
    add_expansion_arguments,
    expander_from_args,
    reciprocal_rank_fusion,
    search_with_expansions,
)
from agent_context_substrate.retrieval_types import RetrievalHit


def _hit(hit_id: str, score: float = 1.0) -> RetrievalHit:
    return RetrievalHit(
        hit_id=hit_id, source_type="packet", source_path="", title=hit_id, snippet="", score=score, provenance=[hit_id]
    )


def test_rrf_rewards_hits_that_several_lists_agree_on() -> None:
    fused = reciprocal_rank_fusion(
        [[_hit("a"), _hit("b"), _hit("c")], [_hit("c"), _hit("b")], [_hit("b"), _hit("d")]],
        k=60,
    )

    assert [hit.hit_id for hit in fused] == ["b", "c", "a", "d"]
    assert fused[0].score == round(1 / 62 + 1 / 62 + 1 / 61, 6)


def test_search_with_expansions_fuses_rewrites_and_still_abstains() -> None:
    corpus = {
        "세션 시작 때 이전 작업 불러오기": [_hit("noise"), _hit("brief")],
        "SessionStart recovery brief": [_hit("brief"), _hit("hook")],
        "unanswerable question": [],
        "paraphrase of it": [_hit("random")],
    }
    calls: list[tuple[str, int]] = []

    def search(query: str, *, limit: int, **kwargs: object) -> list[RetrievalHit]:
        calls.append((query, limit))
        return corpus.get(query, [])[:limit]

    fused = search_with_expansions(
        "세션 시작 때 이전 작업 불러오기",
        expansions=["SessionStart recovery brief", "세션 시작 때 이전 작업 불러오기 "],
        limit=2,
        search=search,
        project_root=Path("."),
    )
    assert [hit.hit_id for hit in fused] == ["brief", "noise"]
    # The duplicate rewrite is dropped; each list asks for twice the final limit.
    assert calls == [("세션 시작 때 이전 작업 불러오기", 4), ("SessionStart recovery brief", 4)]

    assert search_with_expansions("unanswerable question", expansions=["paraphrase of it"], limit=3, search=search) == []
    assert [hit.hit_id for hit in search_with_expansions("SessionStart recovery brief", expansions=[], limit=1, search=search)] == ["brief"]


def test_rewrite_cannot_reintroduce_measurements_for_another_environment(tmp_path):
    wiki = tmp_path / "wiki"
    pages = wiki / "20 지식"
    pages.mkdir(parents=True)
    (pages / "values.md").write_text(
        "# Vega latency\nVega CLI p95 latency 59 ms. Vega desktop p95 latency 35 ms.", encoding="utf-8",
    )
    (pages / "cli.md").write_text("# Vega CLI\nVega CLI p95 latency 87 ms.", encoding="utf-8")
    hits = search_with_expansions(
        "What is the current Vega desktop p95 latency in ms?",
        expansions=["Vega CLI p95 latency", "Vega latency"],
        project_root=tmp_path, wiki_root=wiki,
    )
    assert [h.source_path for h in hits] == ["20 지식/values.md"]
    assert "35 ms" in hits[0].snippet and "59 ms" not in hits[0].snippet


@pytest.mark.parametrize(("query", "rewrite"), [
    ("Orion 5번 장비의 주기는 몇 분?", "Orion 6번 장비의 주기는 몇 분?"),
    ("Orion 4채널 전송 속도", "Orion 2채널 전송 속도"),
    ("Orion 3층 현장 기록", "Orion 5층 현장 기록"),
    ("Orion 시운전에서 몇 명이 참석했고 지연은 몇 초?", "Orion 시운전 참석자는 몇 명?"),
    ("What is the Orion model number?", "What is the Orion serial number?"),
    ("What is the Orion initial wait in minutes?", "What is the Orion wait in minutes?"),
    ("Orion Delta 장비 가격은 몇 달러?", "Orion Delta와 Orion Nova의 장비 가격은 몇 달러?"),
])
def test_rewrite_preserves_explicit_constraints_and_cannot_replace_the_preview(query, rewrite):
    def search(text, **kwargs):
        return [_hit("primary")] if text == query else [_hit("wrong-subject"), _hit("primary")]

    hits = search_with_expansions(query, expansions=[rewrite], limit=2, search=search)
    assert [hit.hit_id for hit in hits] == ["primary"]


def test_matching_scope_can_still_introduce_a_synonym_hit():
    def search(text, **kwargs):
        return [_hit("primary")] if "주기" in text else [_hit("alternate")]

    hits = search_with_expansions("Orion 3호 작동 주기는 몇 분?", expansions=["Orion 3호 작동 간격 몇 분"],
                                  limit=2, search=search)
    assert [hit.hit_id for hit in hits] == ["primary", "alternate"]


def test_cached_query_expander_caches_and_skips_failures(tmp_path: Path) -> None:
    calls: list[str] = []

    def expander(query: str) -> list[str]:
        calls.append(query)
        if query == "boom":
            raise RuntimeError("llm down")
        return [f"{query} rewrite", query, f"{query} rewrite", "a", "b", "c"]

    cache_path = tmp_path / "cache" / "query_expansions.json"
    cached = CachedQueryExpander(expander, cache_path=cache_path, label="codex-cli")

    assert cached("q") == ["q rewrite", "a", "b"]
    assert cached("q") == ["q rewrite", "a", "b"]
    assert cached("boom") == [] and cached("boom") == []
    assert calls == ["q", "boom", "boom"]
    assert (cached.calls, cached.failures) == (3, 2)

    reopened = CachedQueryExpander(expander, cache_path=cache_path, label="codex-cli")
    assert reopened("q") == ["q rewrite", "a", "b"]
    assert len(json.loads(cache_path.read_text(encoding="utf-8"))) == 1


def test_expansion_is_off_by_default(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    add_expansion_arguments(parser)

    assert expander_from_args(parser.parse_args([]), project_root=tmp_path) is None
