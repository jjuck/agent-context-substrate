from collections import Counter
from dataclasses import replace
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path

import pytest

from agent_context_substrate.search_index import fts5_trigram_available


# Load only the benchmark script when running against an isolated wheel.
# Adding the checkout to sys.path could silently test a different build.
_script = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_memory.py"
_spec = spec_from_file_location("benchmark_memory", _script)
assert _spec is not None and _spec.loader is not None
benchmark_memory = module_from_spec(_spec)
_spec.loader.exec_module(benchmark_memory)


def test_interleave_balances_positions_and_ten_repeat_predecessors():
    routes = set(benchmark_memory.ROUTES)
    for ordinal in range(7):
        orders = [benchmark_memory._order(ordinal, repeat) for repeat in range(10)]
        assert all(set(order) == routes for order in orders)
        assert all(set(column) == routes for column in zip(*orders[:5], strict=True))
        precedes = Counter(pair for order in orders for pair in zip(order, order[1:]))
        assert precedes == {(first, second): 2 for first in routes for second in routes if first != second}


@pytest.fixture
def synthetic_corpus(tmp_path, monkeypatch):
    if not fts5_trigram_available():
        pytest.skip("the benchmark requires SQLite FTS5 with trigram")
    cutoff = "2025-01-20T00:00:00Z"
    query = {
        "id": "known", "task_id": "task-1", "split": "development", "before": cutoff,
        "query": "Orion scheduler", "mode": "knowledge",
        "expected": ["claim:prior"], "forbidden": ["claim:future"],
    }
    queries = [query, {
        "id": "empty", "task_id": "task-2", "split": "development", "before": cutoff,
        "query": "UnrelatedQuasar", "abstain": True,
    }]
    (tmp_path / "queries.jsonl").write_text("\n".join(map(json.dumps, queries)), encoding="utf-8")
    atoms = tmp_path / "project/data/atoms"
    atoms.mkdir(parents=True)
    rows = [
        {"atom_id": key, "session_id": key, "available_at": when, "evidence_message_ids": [1],
         "text": "Orion scheduler / 오리온 스케줄러: The scheduler starts after the source index is ready."}
        for key, when in [("prior", "2025-01-02T12:00:00Z"), ("future", "2025-02-01T12:00:00Z")]
    ]
    (atoms / "claims.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    monkeypatch.setattr(benchmark_memory, "CORPUS", tmp_path)
    return tmp_path


def test_interleaved_and_default_measure_same_synthetic_quality(synthetic_corpus):
    sequential = benchmark_memory.benchmark("development", 1, 2000)
    interleaved = benchmark_memory.benchmark("development", 5, 2000, interleave=True)
    original = sequential["conditions"]
    conditions = interleaved["conditions"]
    assert "measurement_schedule" not in original
    assert conditions["stable"] and conditions["measurement_schedule"] == "interleaved"
    assert conditions["context_chars"] == 2000
    assert conditions["query_sha256"] == hashlib.sha256((synthetic_corpus / "queries.jsonl").read_bytes()).hexdigest()
    assert conditions["snapshots"] == original["snapshots"]
    assert conditions["snapshots"][0]["excluded"] == 1
    assert not (synthetic_corpus / "project/data/index").exists()
    for route in benchmark_memory.ROUTES:
        assert interleaved[route]["metric_counts"] == sequential[route]["metric_counts"]
        assert not interleaved[route]["differing_repeat_query_ids"]
    assert interleaved["baseline"]["metric_counts"]["recall@5"]["numerator"] == 1
    assert interleaved["baseline"]["metric_counts"]["forbidden_rate@10"]["numerator"] == 0
    for stage in benchmark_memory.STAGES:
        section = interleaved[stage]
        assert section["latency_ms"]["p95"] > 0
        assert section["graph_p95_share"] == section["graph_p95_ms"] / section["latency_ms"]["p95"]


def test_interleaved_records_changed_visible_evidence_and_scores_first_observation(synthetic_corpus, monkeypatch):
    search = benchmark_memory.search_knowledge
    calls = Counter()

    def changing(text, **kwargs):
        hits = search(text, **kwargs)
        if "Orion scheduler" in text:
            stage = kwargs.get("memory_stage")
            calls[stage] += 1
            if stage == "tree" and calls[stage] == 1:
                return []
            if stage == "relations" and calls[stage] == 2:
                return [replace(hit, snippet=hit.snippet.upper()) for hit in hits]
        return hits

    monkeypatch.setattr(benchmark_memory, "search_knowledge", changing)
    result = benchmark_memory.benchmark("development", 5, 2000, interleave=True)
    assert not result["conditions"]["stable"]
    assert result["tree"]["differing_repeat_query_ids"] == ["known"]
    assert result["tree"]["metric_counts"]["recall@5"]["numerator"] == 0
    assert result["tree"]["misses_at_5"] == {"known": "ranking"}
    assert result["relations"]["differing_repeat_query_ids"] == ["known"]
    assert result["relations"]["metric_counts"]["recall@5"]["numerator"] == 1


def test_interleaved_requires_full_rotation():
    with pytest.raises(ValueError, match="positive multiple"):
        benchmark_memory.benchmark("development", 3, 2000, interleave=True)
