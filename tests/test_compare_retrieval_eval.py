from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from agent_context_substrate.retrieval_eval import run_retrieval_eval
from agent_context_substrate.retrieval_types import RetrievalHit


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compare_retrieval_eval.py"


@pytest.fixture
def reports(tmp_path):
    queries = [
        {"id": str(i), "task_id": f"task-{i}", "category": "synthetic", "split": "development", "query": str(i),
         "expected": [f"claim:{i}"], "forbidden": ["claim:withdrawn"]}
        for i in range(10)
    ]
    queries.append({
        "id": "empty", "task_id": "task-empty", "split": "development", "query": "empty", "abstain": True,
    })
    (tmp_path / "queries.jsonl").write_text("\n".join(map(json.dumps, queries)), encoding="utf-8")

    def evaluate(hits, p95):
        def search(query, **kwargs):
            if query != "empty" and int(query) < hits:
                return [RetrievalHit(query, "atom", "", "", "", 1.0, [f"claim:{query}"])]
            return []

        report = run_retrieval_eval(
            tmp_path, search=search, split="development", backend="lexical", repeats=1,
        )
        # Fixed timings exercise exact acceptance boundaries without flaky wall-clock expectations.
        report["latency_ms"] = {"p50": 1, "p95": p95}
        return report

    return evaluate(6, 10), evaluate(7, 11)


def _run(tmp_path, reports, *options, timing=None):
    paths = [tmp_path / "reference.json", tmp_path / "candidate.json"]
    for path, report in zip(paths, reports, strict=True):
        path.write_text(json.dumps(report), encoding="utf-8")
    command = [sys.executable, str(SCRIPT), *map(str, paths), *options]
    if timing is not None:
        timing_path = tmp_path / "timing.json"
        timing_path.write_text(json.dumps(timing), encoding="utf-8")
        command.extend(["--timing-reference", str(timing_path)])
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_exact_acceptance_boundaries_with_full_local_reports(tmp_path, reports):
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["verdict"] == "pass"
    assert report["candidate"]["counts"]["recall@5"] == {"numerator": 7, "denominator": 10}
    assert report["candidate"]["counts"]["abstain_accuracy"] == {"numerator": 1, "denominator": 1}
    assert report["generated_answer_accuracy"] == "unmeasured"


def test_timing_requires_host_confirmation_and_supports_separate_reference(tmp_path, reports):
    result = _run(tmp_path, reports)
    assert result.returncode == 2
    assert json.loads(result.stdout)["timing"]["reason"] == "same_host_not_confirmed"
    timing = deepcopy(reports[0])
    timing["latency_ms"]["p95"] = 9.99
    result = _run(tmp_path, reports, "--same-host", timing=timing)
    assert result.returncode == 1, result.stderr
    report = json.loads(result.stdout)
    assert report["timing"]["reference_sha256"] != report["quality_reference"]["sha256"]
    assert report["gates"]["p95_at_most_10_percent_slower"] == "fail"
    timing["conditions"]["machine"] = "different"
    result = _run(tmp_path, reports, "--same-host", timing=timing)
    assert result.returncode == 2
    assert "timing environment" in result.stderr


def test_missing_and_unlabeled_forbidden_evidence_are_distinguished(tmp_path, reports):
    for report in reports:
        report["metric_counts"]["forbidden_rate@10"]["denominator"] = 0
        del report["forbidden_rate@10"]
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 2
    assert json.loads(result.stdout)["gates"]["zero_labeled_forbidden_hits_at_10"] == "unmeasured"
    del reports[1]["metric_counts"]["forbidden_rate@10"]
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 2
    assert "invalid comparison" in result.stderr


def test_forbidden_hit_and_insufficient_recall_gain_fail(tmp_path, reports):
    prior, candidate = reports
    prior = deepcopy(candidate)
    prior["latency_ms"]["p95"] = 10
    candidate["metric_counts"]["forbidden_rate@10"]["numerator"] = 1
    candidate["forbidden_rate@10"] = 0.1
    candidate["per_query"][0]["ranked_evidence"].append(["claim:withdrawn"])
    result = _run(tmp_path, (prior, candidate), "--same-host")
    assert result.returncode == 1, result.stderr
    gates = json.loads(result.stdout)["gates"]
    assert gates["zero_labeled_forbidden_hits_at_10"] == gates["recall_gain_at_least_10_points"] == "fail"


def test_timing_reference_cannot_be_candidate_or_have_different_ranked_evidence(tmp_path, reports):
    prior, candidate = reports
    candidate["latency_ms"]["p95"] = 30
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 1, result.stderr
    for timing in (candidate, deepcopy(prior)):
        if timing is not candidate:
            timing["per_query"][0]["ranked_evidence"][0].append("claim:different-evidence")
        result = _run(tmp_path, reports, "--same-host", timing=timing)
        assert result.returncode == 2
        assert "timing reference quality counts or ranked evidence" in result.stderr


@pytest.mark.parametrize("contradiction, message", [
    ("empty_ranks", "recall counts exceed available ranked evidence"),
    ("empty_rank_item", "invalid ranked evidence"),
    ("missing_misses", "query misses disagree with counts"),
    ("impossible_mrr", "reciprocal rank disagrees with recall counts"),
])
def test_impossible_rank_or_count_reports_cannot_pass(tmp_path, reports, contradiction, message):
    candidate = reports[1]
    if contradiction == "empty_ranks":
        for row in candidate["per_query"]:
            row["ranked_evidence"] = []
    elif contradiction == "empty_rank_item":
        candidate["per_query"][0]["ranked_evidence"] = [[]]
    elif contradiction == "missing_misses":
        candidate["misses"] = []
    else:
        candidate["metric_counts"]["mrr"]["numerator"] = 0
        candidate["mrr"] = 0
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 2
    assert message in result.stderr


@pytest.mark.parametrize("condition,value", [
    ("query_sha256", "e" * 64), ("backend", "hybrid"), ("context_chars", 13000), ("split", "all"),
])
def test_different_inputs_or_config_are_rejected(tmp_path, reports, condition, value):
    reports[0]["conditions"][condition] = value
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 2
    assert "invalid comparison" in result.stderr


def test_stale_snapshot_fingerprint_is_rejected(tmp_path, reports):
    reports[0]["conditions"]["snapshots"][0]["sha256"] = "0" * 64
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 2
    assert "snapshot fingerprint" in result.stderr


def test_empty_result_is_required_even_if_all_other_gates_pass(tmp_path, reports):
    current = reports[1]
    current["per_query"][-1]["ranked_evidence"] = [["claim:unrelated"]]
    current["metric_counts"]["abstain_accuracy"]["numerator"] = 0
    current["abstain_accuracy"] = 0.0
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 1
    assert json.loads(result.stdout)["gates"]["empty_when_abstention_required"] == "fail"


def test_unstable_repeat_or_unverified_build_is_rejected(tmp_path, reports):
    for wheel, report in zip(("a", "b"), reports, strict=True):
        report["conditions"].update(wheel_sha256=wheel * 64, evaluator_sha256="c" * 64)
    options = ("--same-host", "--expect-reference-sha256", "a" * 64, "--expect-candidate-sha256", "b" * 64)
    result = _run(tmp_path, reports, *options)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["candidate"]["wheel_sha256"] == "b" * 64
    assert _run(tmp_path, reports, *options[:-2]).returncode == 2
    for key, value in (("wheel_sha256", "a" * 64), ("wheel_sha256", "d" * 64),
                       ("evaluator_sha256", "d" * 64), ("sqlite", "0.0")):
        left, right = deepcopy(reports)
        right["conditions"][key] = value
        assert _run(tmp_path, (left, right), *options).returncode == 2
    different = deepcopy(reports[0])
    different["conditions"]["wheel_sha256"] = "e" * 64
    assert _run(tmp_path, reports, *options, timing=different).returncode == 2
    reports[1]["differing_repeat_query_ids"] = ["0"]
    assert _run(tmp_path, reports, *options).returncode == 2


def test_paired_latency_requires_complete_schedule_and_matching_run(tmp_path, reports):
    observations = [
        ["search", row["id"], 0, "candidate" if i % 2 else "reference"]
        for i, row in enumerate(reports[0]["per_query"])
    ]
    pairing = {
        "schema_version": 1, "run_id": "1" * 32,
        "reference_wheel_sha256": "a" * 64, "candidate_wheel_sha256": "b" * 64,
        "observations": observations,
    }
    for role, report in zip(("reference", "candidate"), reports, strict=True):
        report["conditions"].update(
            pairing=deepcopy(pairing), wheel_sha256=pairing[f"{role}_wheel_sha256"], evaluator_sha256="c" * 64,
        )
    result = _run(tmp_path, reports, "--same-host")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["timing"]["pairing"]["paired_observations"] == len(observations)
    reference, candidate = deepcopy(reports)
    reference["conditions"]["pairing"]["run_id"] = "2" * 32
    result = _run(tmp_path, (reference, candidate), "--same-host")
    assert result.returncode == 2 and "matching run and wheel roles" in result.stderr
    reference["conditions"]["pairing"]["observations"][0][-1] = "candidate"
    result = _run(tmp_path, (reference, candidate), "--same-host")
    assert result.returncode == 2 and "invalid order" in result.stderr
    del reference["conditions"]["pairing"]
    result = _run(tmp_path, (reference, candidate), "--same-host")
    assert result.returncode == 2 and "input or configuration mismatch" in result.stderr
    result = _run(tmp_path, reports, "--same-host", timing=reference)
    assert result.returncode == 2 and "timing reference input or configuration mismatch" in result.stderr
