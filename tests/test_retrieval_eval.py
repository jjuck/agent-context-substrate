from __future__ import annotations

from pathlib import Path
import json

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.retrieval_eval import EvalQuery, quality_metrics, run_retrieval_eval

CORPUS = Path(__file__).parent / "fixtures" / "retrieval_eval"


def test_fixture_corpus_matches_recorded_lexical_baseline() -> None:
    report = run_retrieval_eval(CORPUS, repeats=1)
    baseline = json.loads((CORPUS / "baseline.lexical.json").read_text(encoding="utf-8"))

    assert quality_metrics(report) == baseline
    assert report["queries"] == 17
    assert set(report["latency_ms"]) == {"p50", "p95"}


def test_eval_never_writes_into_the_corpus() -> None:
    before = sorted(path.relative_to(CORPUS).as_posix() for path in CORPUS.rglob("*"))
    run_retrieval_eval(CORPUS, repeats=1)
    assert sorted(path.relative_to(CORPUS).as_posix() for path in CORPUS.rglob("*")) == before


def test_metrics_count_rank_full_evidence_forbidden_and_abstain(tmp_path: Path) -> None:
    (tmp_path / "queries.jsonl").write_text(
        "\n".join(
            json.dumps(item)
            for item in [
                {"id": "a", "category": "c", "query": "q", "expected": ["x", "y"], "forbidden": ["bad"]},
                {"id": "b", "category": "c", "query": "q", "abstain": True},
            ]
        ),
        encoding="utf-8",
    )

    class Hit:
        def __init__(self, ids):
            self.provenance = ids

    def fake_search(query, **kwargs):
        return [Hit(["z"]), Hit(["bad"]), Hit(["x"])]

    report = run_retrieval_eval(tmp_path, search=fake_search, ks=(2, 5), repeats=1)

    assert report["recall@2"] == 0.0
    assert report["recall@5"] == 1.0
    assert report["full_recall@5"] == 0.0  # "y" never came back
    assert report["mrr"] == pytest.approx(1 / 3)
    assert report["forbidden_rate@5"] == 1.0
    assert report["abstain_accuracy"] == 0.0


def test_query_must_expect_something_or_abstain() -> None:
    with pytest.raises(ValueError):
        EvalQuery.from_dict({"id": "x", "query": "q"})


def test_cli_fails_on_regression_against_a_stricter_baseline(tmp_path: Path, capsys) -> None:
    strict = tmp_path / "strict.json"
    strict.write_text(json.dumps({"mrr": 1.0}), encoding="utf-8")

    code = main(["eval-retrieval", "--corpus", str(CORPUS), "--repeats", "1", "--baseline", str(strict), "--fail-on-regression"])

    assert code == 1
    assert "regressions=mrr" in capsys.readouterr().out


def test_cli_json_output_stays_parseable_with_baseline(tmp_path: Path, capsys) -> None:
    strict = tmp_path / "strict.json"
    strict.write_text(json.dumps({"mrr": 1.0}), encoding="utf-8")

    code = main(["eval-retrieval", "--corpus", str(CORPUS), "--repeats", "1", "--baseline", str(strict), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["baseline_comparison"]["regressions"] == ["mrr"]
    assert payload["baseline_comparison"]["deltas"]["mrr"]["baseline"] == 1.0

