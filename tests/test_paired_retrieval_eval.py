import json
from multiprocessing import active_children
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from agent_context_substrate import retrieval_eval
from agent_context_substrate.retrieval_types import RetrievalHit


def _queries(root: Path) -> None:
    queries = [
        {"id": str(i), "task_id": f"task-{i}", "split": "development", "query": str(i),
         "expected": [f"claim:{i}"], "forbidden": ["claim:obsolete"]}
        for i in range(3)
    ]
    (root / "queries.jsonl").write_text("\n".join(map(json.dumps, queries)), encoding="utf-8")


@pytest.fixture
def benchmark(monkeypatch):
    # Spawned workers must be able to import the script even under python -I.
    # Leave the checkout's src directory off the installed-wheel search path.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import benchmark_retrieval

    return benchmark_retrieval


@pytest.fixture
def wheels(tmp_path, monkeypatch, benchmark):
    _queries(tmp_path)
    monkeypatch.setenv("ACS_TEST_PAIR_TRACE", str(tmp_path / "trace.txt"))
    source = benchmark.ROOT / "src/agent_context_substrate"
    builds = {}
    for role in ("reference", "candidate"):
        wheel = tmp_path / f"{role}.whl"
        with ZipFile(wheel, "w") as zipped:
            for path in source.rglob("*.py"):
                name = "agent_context_substrate/" + path.relative_to(source).as_posix()
                if name == "agent_context_substrate/retrieval.py":
                    zipped.writestr(name, path.read_text(encoding="utf-8") + f"""

def search_knowledge(query, **kwargs):
    import os
    from time import sleep
    trace = Path(os.environ["ACS_TEST_PAIR_TRACE"])
    flag = trace.with_suffix(".lock")
    # Exclusive file creation fails if both workers enter a search together.
    flag.open("x").close()
    try:
        if os.environ.get("ACS_TEST_PAIR_FAIL") and {role!r} == "candidate":
            raise RuntimeError("synthetic worker failure")
        sleep(0.002)
        with trace.open("a", encoding="utf-8") as handle:
            handle.write({role!r} + ":" + query + "\\n")
        return [RetrievalHit(query, "atom", "", "", "", 1.0, ["claim:" + query])]
    finally:
        flag.unlink()
""")
                else:
                    zipped.write(path, name)
        builds[role] = wheel, benchmark.digest(wheel)
    return benchmark, builds


def _run(wheels, root, timeout=20):
    benchmark, builds = wheels
    return benchmark._paired_backend(
        builds, benchmark.digest(benchmark.EVALUATOR),
        root, "development", "lexical", 2, timeout, "a" * 32,
    )


def test_paired_workers_search_serially_with_balanced_observations(tmp_path, wheels):
    reports = _run(wheels, tmp_path)
    reference, candidate = (reports[role][0] for role in ("reference", "candidate"))
    pairing = reference["conditions"]["pairing"]
    assert candidate["conditions"]["pairing"] == pairing
    records = pairing["observations"]
    expected = [
        [route, str(query), repeat, "candidate" if (query + phase + repeat) % 2 else "reference"]
        for query in range(3) for phase, route in enumerate(("search", "recent_only")) for repeat in range(2)
    ]
    assert records == expected
    observed = (tmp_path / "trace.txt").read_text(encoding="utf-8").splitlines()
    assert observed == [
        f"{role}:{query}"
        for route, query, _, first in expected if route == "search"
        for role in (first, {"candidate": "reference", "reference": "candidate"}[first])
    ]
    for report in (reference, candidate):
        assert report["metric_counts"]["recall@5"] == {"numerator": 3, "denominator": 3}
        assert not report["differing_repeat_query_ids"]
        assert not report["recent_only"]["differing_repeat_query_ids"]


def test_worker_error_reaps_other_worker(tmp_path, wheels, monkeypatch):
    monkeypatch.setenv("ACS_TEST_PAIR_FAIL", "1")
    prior = set(active_children())
    with pytest.raises(RuntimeError, match="synthetic worker failure"):
        _run(wheels, tmp_path)
    assert set(active_children()) <= prior


def test_worker_timeout_reaps_both_workers_and_removes_scratch(tmp_path, wheels, benchmark, monkeypatch):
    monkeypatch.setattr(benchmark.tempfile, "tempdir", str(tmp_path))
    prior = set(active_children())
    with pytest.raises(TimeoutError, match="Timed out waiting"):
        _run(wheels, tmp_path, timeout=0.001)
    assert set(active_children()) <= prior
    assert not list(tmp_path.glob("acs-paired-retrieval-*"))


def test_hooks_leave_first_result_scoring_and_timing_intact(tmp_path, monkeypatch):
    _queries(tmp_path)
    now = 0

    def barrier(phase, route, query, repeat):
        nonlocal now
        now += 10

    def search(query, **kwargs):
        nonlocal now
        now += 0.125
        if now >= 30:
            return [RetrievalHit(query, "atom", "", "", "", 1.0, [f"claim:{query}"])]
        return []

    monkeypatch.setattr(retrieval_eval, "time", SimpleNamespace(perf_counter=lambda: now))
    report = retrieval_eval.run_retrieval_eval(
        tmp_path, search=search, split="development", repeats=2, repeat_hook=barrier,
    )
    assert report["latency_ms"] == {"p50": 125, "p95": 125}
    assert report["differing_repeat_query_ids"] == ["0"]
    assert report["misses"] == ["0"]
