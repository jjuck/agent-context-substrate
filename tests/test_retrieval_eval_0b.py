from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.retrieval_eval import load_eval_queries, quality_metrics, run_retrieval_eval
from agent_context_substrate.retrieval_eval_snapshot import stage_snapshot

CORPUS = Path(__file__).parent / "fixtures" / "retrieval_eval_0b"


def test_sixty_anonymous_challenges_have_task_disjoint_balanced_splits():
    queries = load_eval_queries(CORPUS / "queries.jsonl")
    assert len(queries) == 60
    assert set(Counter(q.category for q in queries).values()) == {10}
    assert Counter(q.split for q in queries) == {"development": 30, "holdout": 30}
    assert {q.task_id for q in queries if q.split == "development"}.isdisjoint(
        q.task_id for q in queries if q.split == "holdout"
    )
    assert all(q.forbidden_conclusions and q.before for q in queries)
    assert all(len(q.targets) == 2 for q in queries if q.category == "multi_session")


def test_split_leak_rejected_before_subset_selection(tmp_path):
    rows = [
        {"id": str(i), "task_id": "same-task", "split": split, "query": "q", "expected": ["x"]}
        for i, split in enumerate(["development", "holdout"])
    ]
    (tmp_path / "queries.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    with pytest.raises(ValueError, match="leaks"):
        run_retrieval_eval(tmp_path, split="holdout")


def _corpus(tmp_path):
    corpus = tmp_path / "corpus"
    atoms = corpus / "project/data/atoms"
    atoms.mkdir(parents=True)
    (corpus / "wiki/knowledge").mkdir(parents=True)
    (atoms / "claims.jsonl").write_text(
        json.dumps(
            {
                "atom_id": "old",
                "text": "zebracache old evidence",
                "available_at": "2025-01-01T00:00:00Z",
                "session_id": "00000001-0000-4000-8000-000000000000",
            }
        )
        + "\n"
    )
    (corpus / "queries.jsonl").write_text(
        json.dumps({"id": "q", "query": "zebracache", "expected": ["claim:old"], "before": "2025-02-01T00:00:00Z"})
        + "\n"
    )
    return corpus


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_future_unknown_and_boundary_material_cannot_change_index_or_ranking(tmp_path, backend):
    corpus = _corpus(tmp_path)
    before = run_retrieval_eval(corpus, backend=backend, repeats=1)
    atoms = corpus / "project/data/atoms/claims.jsonl"
    with atoms.open("a") as stream:
        for i, timestamp in enumerate([None, "2025-02-01T00:00:00Z", "2025-03-01T00:00:00Z"]):
            stream.write(
                json.dumps({"atom_id": f"future-{i}", "text": "zebracache " * 100, "available_at": timestamp}) + "\n"
            )
    (corpus / "wiki/knowledge/undated.md").write_text("# zebracache\n" * 100)
    (corpus / "wiki/knowledge/future.md").write_text("# zebracache future\n" * 100)
    (corpus / "snapshot.json").write_text(json.dumps({"files": {"wiki/knowledge/future.md": "2025-03-01T00:00:00Z"}}))
    after = run_retrieval_eval(corpus, backend=backend, repeats=1)
    assert quality_metrics(before) == quality_metrics(after)
    assert before["per_query"] == after["per_query"]
    assert before["conditions"]["snapshots"][0]["sha256"] == after["conditions"]["snapshots"][0]["sha256"]
    assert after["conditions"]["snapshots"][0]["excluded"] == 5


def test_undated_legacy_session_uses_end_and_never_start_time(tmp_path):
    corpus = _corpus(tmp_path)
    atoms = corpus / "project/data/atoms/claims.jsonl"
    row = json.loads(atoms.read_text())
    row.pop("available_at")
    atoms.write_text(json.dumps(row) + "\n")
    from datetime import datetime, timezone

    sid = row["session_id"]
    for month, expected in [(1, True), (3, False)]:
        project, _, _ = stage_snapshot(
            corpus / "project",
            corpus / "wiki",
            tmp_path / f"out-{month}",
            cutoff="2025-02-01T00:00:00Z",
            session_ends={sid: datetime(2025, month, 1, tzinfo=timezone.utc)},
        )
        assert bool((project / "data/atoms/claims.jsonl").read_text().strip()) == expected


def test_snapshot_manifest_takes_latest_time_and_drops_generated_or_private_state(tmp_path):
    corpus = _corpus(tmp_path)
    raw = corpus / "project/data/exports/raw/private.json"
    raw.parent.mkdir(parents=True)
    raw.write_text("{}")
    index = corpus / "project/data/index/search.sqlite3"
    index.parent.mkdir(parents=True)
    index.write_bytes(b"future search index")
    (corpus / "wiki/knowledge/private.bin").write_bytes(b"private")
    project, wiki, manifest = stage_snapshot(
        corpus / "project",
        corpus / "wiki",
        tmp_path / "out",
        cutoff="2025-02-01T00:00:00Z",
        manifest={"files": {"project/data/atoms/claims.jsonl": "2025-03-01T00:00:00Z"}},
    )
    assert not (project / "data/atoms/claims.jsonl").exists()
    assert not list(project.rglob("*.sqlite3"))
    assert not list(project.rglob("private.json"))
    assert not list(wiki.rglob("*.bin"))
    assert "private" not in json.dumps(manifest)


def test_repeated_evaluation_reproduces_quality_snapshot_and_preserves_sources():
    def hashes():
        return {
            p.relative_to(CORPUS).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in CORPUS.rglob("*")
            if p.is_file()
        }

    before = hashes()
    a = run_retrieval_eval(CORPUS, repeats=1, split="holdout", compare_recent=True, backend="hybrid")
    b = run_retrieval_eval(CORPUS, repeats=1, split="holdout", compare_recent=True, backend="hybrid")
    assert quality_metrics(a) == quality_metrics(b)
    assert quality_metrics(a["recent_only"]) == quality_metrics(b["recent_only"])
    assert a["conditions"]["snapshots"] == b["conditions"]["snapshots"]
    assert hashes() == before
    assert a["metric_counts"]["recall@5"]["denominator"] == 25
    assert a["wrong_answer_confirmation"]["numerator"] is None
    assert a["recent_only"]["queries"] == 30


def test_context_budget_applies_to_both_paths():
    report = run_retrieval_eval(CORPUS, repeats=1, split="development", compare_recent=True, context_chars=1)
    assert all(q["context_chars"] <= 1 for q in report["per_query"])
    assert all(q["context_chars"] <= 1 for q in report["recent_only"]["per_query"])
    assert report["recall@5"] == report["recent_only"]["recall@5"] == 0


def test_new_cli_comparison_is_json_and_has_conditions(capsys):
    assert (
        main(
            [
                "eval-retrieval",
                "--corpus",
                str(CORPUS),
                "--split",
                "holdout",
                "--compare-recent",
                "--backend",
                "lexical",
                "--repeats",
                "1",
                "--json",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["queries"] == report["recent_only"]["queries"] == 30
    assert report["conditions"]["split"] == "holdout"


@pytest.mark.parametrize("kwargs", [{"repeats": 0}, {"ks": ()}, {"context_chars": 0}, {"recent_sessions": 0}])
def test_invalid_conditions_rejected(kwargs):
    with pytest.raises(ValueError):
        run_retrieval_eval(CORPUS, **kwargs)


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
@pytest.mark.parametrize("split", ["development", "holdout"])
def test_ranking_improves_on_recorded_challenge_baselines(backend, split):
    report = run_retrieval_eval(CORPUS, backend=backend, split=split, compare_recent=True, repeats=1)
    current = quality_metrics(report)
    baseline = json.loads((CORPUS / f"baseline.{backend}.{split}.json").read_text())
    assert current.keys() == baseline.keys()
    for metric, value in baseline.items():
        if "forbidden_rate" in metric:
            assert current[metric] <= value, metric
        else:
            assert current[metric] >= value, metric
    for metric in ("recall@5", "recall@10", "full_recall@10", "abstain_accuracy"):
        assert current[metric] == 1.0
    expected_mrr = {("hybrid", "development"): 0.98, ("hybrid", "holdout"): 0.96}
    assert current["mrr"] == expected_mrr.get((backend, split), 1.0)
    assert current["forbidden_rate@10"] == 0
    assert quality_metrics(report["recent_only"]) == json.loads((CORPUS / f"baseline.recent.{split}.json").read_text())
    guarded = report["metric_counts"]["forbidden_rate@10"]
    assert report["forbidden_rate@10"] == guarded["numerator"] / guarded["denominator"]


def test_snapshot_never_walks_repository_virtualenv(tmp_path, monkeypatch):
    corpus = _corpus(tmp_path)
    original = Path.lstat

    def checked(path, *args, **kwargs):
        if ".venv" in path.parts:
            raise AssertionError("repository virtualenv must never be inspected")
        return original(path, *args, **kwargs)

    private = corpus / "project/.venv/lib64/private.json"
    private.parent.mkdir(parents=True)
    private.write_text("invalid JSON must never be parsed")
    monkeypatch.setattr(Path, "lstat", checked)
    project, _, _ = stage_snapshot(corpus / "project", corpus / "wiki", tmp_path / "out", cutoff="2025-02-01T00:00:00Z")
    assert (project / "data/atoms/claims.jsonl").exists()


def test_epoch_timestamps_and_malformed_dates_fail_closed(tmp_path):
    from agent_context_substrate.retrieval_eval_snapshot import availability, parse_time

    assert parse_time("1776644464.1149573").year == 2026
    assert parse_time(1735689600).isoformat() == "2025-01-01T00:00:00+00:00"
    corpus = _corpus(tmp_path)
    path = corpus / "project/data/atoms/claims.jsonl"
    row = json.loads(path.read_text())
    row["updated_at"] = "bad-date"
    path.write_text(json.dumps(row) + "\n")
    assert availability(row).year == 9999
    project, _, _ = stage_snapshot(corpus / "project", corpus / "wiki", tmp_path / "out", cutoff="2025-02-01T00:00:00Z")
    assert not (project / "data/atoms/claims.jsonl").read_text().strip()
