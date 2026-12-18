from __future__ import annotations

from pathlib import Path
import argparse
import json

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
