from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from agent_context_substrate.token_budget import BUDGET_ENV, BudgetExceeded, reserve_input
from agent_context_substrate.token_telemetry import (
    TELEMETRY_ENV,
    TokenAttempt,
    read_usage_report,
    record_quality_result,
    router_attempt,
    telemetry_context,
)


@pytest.fixture
def budget(tmp_path, monkeypatch):
    path = tmp_path / "budget.json"
    monkeypatch.setenv(BUDGET_ENV, str(path))

    def configure(**values):
        path.write_text(json.dumps(values), encoding="utf-8")
        return path.with_suffix(".budget.sqlite3")

    return configure


def charged(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT SUM(tokens) FROM reservations").fetchone()[0] or 0


def test_disabled_budget_does_not_create_files(tmp_path, monkeypatch):
    monkeypatch.delenv(BUDGET_ENV, raising=False)
    assert reserve_input(stage="summary", prompt="p") is None
    assert list(tmp_path.iterdir()) == []


def test_stage_daily_and_unknown_charge(budget):
    state = budget(daily_input_tokens=9, stage_input_tokens={"summary": 5})
    with pytest.raises(BudgetExceeded, match="stage"):
        reserve_input(stage="summary", prompt="123456")
    with TokenAttempt(provider="fake", model="m", prompt="12345", label="summary") as attempt:
        attempt.usage({"input": 4})
    assert charged(state) == 4
    with TokenAttempt(provider="fake", model="m", prompt="12345", label="summary"):
        pass
    assert charged(state) == 9
    with pytest.raises(BudgetExceeded, match="daily"):
        with TokenAttempt(provider="fake", model="m", prompt="1", label="summary"):
            pytest.fail("provider invoked after exhaustion")


def test_daily_stage_across_models_and_unrelated_stage(budget):
    state = budget(daily_input_tokens=100, daily_stage_input_tokens={"wiki_write": 4})
    for model in ("cheap", "expensive"):
        with TokenAttempt(provider="fake", model=model, prompt="12", label="wiki page"):
            pass
    with pytest.raises(BudgetExceeded, match="daily stage"):
        reserve_input(stage="wiki_write", prompt="1")
    with TokenAttempt(provider="fake", model="m", prompt="12", label="wiki check"):
        pass
    assert charged(state) == 6


def test_router_transfer_and_retry_no_double_charge(budget):
    state = budget(daily_input_tokens=100)
    with router_attempt({"kind": "micro"}):
        for _ in range(2):
            with TokenAttempt(provider="fake", model="m", prompt="123", label="micro") as attempt:
                attempt.usage({"input": 2})
    assert charged(state) == 4


def test_failed_child_admission_cancels_outer_reservation(budget):
    state = budget(daily_input_tokens=50, stage_input_tokens={"summary_micro": 30})
    with pytest.raises(BudgetExceeded):
        with router_attempt({"kind": "micro"}):
            with TokenAttempt(provider="fake", model="m", prompt="x" * 31, label="micro"):
                pytest.fail("denied provider invoked")
    assert charged(state) == 0


def test_concurrent_reservations_are_atomic_and_survive_new_connections(budget):
    state = budget(daily_input_tokens=20)

    def reserve(_):
        try:
            reserve_input(stage="summary", prompt="12345")
            return True
        except BudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(10)))
    assert sum(results) == 4
    assert charged(state) == 20  # unresolved reservations retain crash charges


def test_invalid_config_and_unavailable_state_fail_closed(budget, monkeypatch, tmp_path):
    budget(daily_input_tokens=True)
    with pytest.raises(BudgetExceeded, match="invalid"):
        reserve_input(stage="summary", prompt="p")
    budget(daily_input_tokens=10, state_path=str(tmp_path))
    with pytest.raises(BudgetExceeded, match="unavailable"):
        reserve_input(stage="summary", prompt="p")


def test_quality_comparison_requires_real_matching_verdicts_and_attribution(tmp_path, monkeypatch):
    paths = [tmp_path / "baseline.jsonl", tmp_path / "candidate.jsonl"]
    for path, amount in zip(paths, [100, 70]):
        monkeypatch.setenv(TELEMETRY_ENV, str(path))
        with telemetry_context(task_id="private task path"):
            with TokenAttempt(provider="fake", model="m", prompt="private prompt", label="wiki page") as attempt:
                attempt.usage({"input": amount, "cached": 0, "output": 3})
        record_quality_result(task_id="private task path", passed=True, quality_version="v1")
    result = read_usage_report(paths[1], baseline_path=paths[0])["comparison"]
    assert result["quality_equivalent"] and result["meets_25_percent_input_reduction"]
    assert result["baseline_uncached_input_per_success"] == 100
    assert result["candidate_uncached_input_per_success"] == 70
    assert result["total_cost_nonincrease"] is None
    assert "private task path" not in paths[1].read_text()
    record_quality_result(task_id="private task path", passed=False, quality_version="v1")
    result = read_usage_report(paths[1], baseline_path=paths[0])["comparison"]
    assert result["quality_equivalent"] is False
    assert result["meets_25_percent_input_reduction"] is None


def test_recommendations_require_seven_complete_measured_utc_days(tmp_path):
    path = tmp_path / "usage.jsonl"
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    events = [
        {
            "schema_version": 1,
            "kind": "llm_attempt",
            "stage": "wiki_write",
            "provider": "fake",
            "model": "m",
            "input_tokens": 100,
            "cached_input_tokens": 0,
            "output_tokens": 2,
            "timestamp": (now - timedelta(days=day)).isoformat(),
        }
        for day in range(1, 8)
    ]
    path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    result = read_usage_report(path, now=now)["budget_recommendations"]
    assert result["status"] == "ready"
    assert result["daily_input_tokens"] == 120
    assert result["stage_input_tokens"] == {"wiki_write": 120}
    assert result["daily_stage_input_tokens"] == {"wiki_write": 120}
    events[-1]["input_tokens"] = None
    path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    result = read_usage_report(path, now=now)["budget_recommendations"]
    assert result["status"] == "insufficient-measured-seven-day-window"
    assert result["daily_input_tokens"] is None


def test_actual_usage_over_estimate_stops_subsequent_attempts(budget):
    state = budget(daily_input_tokens=10)
    with TokenAttempt(provider="fake", model="m", prompt="p", label="summary") as attempt:
        attempt.usage({"input": 20})
    assert charged(state) == 20
    with pytest.raises(BudgetExceeded, match="daily"):
        reserve_input(stage="wiki_read", prompt="p")


def test_failure_and_retry_charge_separately_without_running_after_exhaustion(budget, tmp_path):
    import subprocess
    from agent_context_substrate.codex_exec import CodexExecRuntime

    command = tmp_path / "fake.exe"
    command.write_text("")
    state = budget(daily_input_tokens=20)
    calls = []

    def runner(*args, **kwargs):
        calls.append(args)
        # Known usage from failed attempt exhausts the budget before model fallback.
        stdout = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20}})
        return subprocess.CompletedProcess(args, 1, stdout, "model not supported")

    runtime = CodexExecRuntime(project_root=tmp_path, codex_command=str(command), runner=runner)
    with pytest.raises(BudgetExceeded, match="daily"):
        runtime.run_text(prompt="p", error_label="summary")
    assert len(calls) == 1
    assert charged(state) == 20


def test_invalid_quality_or_unattributed_attempts_cannot_claim_reduction(tmp_path, monkeypatch):
    paths = [tmp_path / "a.jsonl", tmp_path / "b.jsonl"]
    for path in paths:
        monkeypatch.setenv(TELEMETRY_ENV, str(path))
        with TokenAttempt(provider="fake", model="m", prompt="p", label="summary") as attempt:
            attempt.usage({"input": 20, "cached": 10, "output": 1})
        record_quality_result(task_id="a", passed=True, quality_version="v1")
    result = read_usage_report(paths[1], baseline_path=paths[0])["comparison"]
    assert result["quality_equivalent"]
    assert result["attempts_attributed"] is False
    assert result["meets_25_percent_input_reduction"] is None


def test_env_task_attribution_reaches_worker_threads(tmp_path, monkeypatch):
    path = tmp_path / "usage.jsonl"
    monkeypatch.setenv(TELEMETRY_ENV, str(path))
    monkeypatch.setenv("ACS_TELEMETRY_TASK_ID", "private task")

    def invoke():
        with TokenAttempt(provider="fake", model="m", prompt="p", label="summary"):
            pass

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(invoke).result()
    record_quality_result(task_id="private task", passed=True, quality_version="v1")
    report = read_usage_report(path)
    assert report["totals"]["task_hashes"] == [report["quality"]["verdicts"][0]["task_hash"]]
    assert report["totals"]["unattributed_calls"] == 0
    assert "private task" not in path.read_text()


def test_host_internal_type_error_never_dispatches_twice(tmp_path, monkeypatch):
    from agent_context_substrate.agent_llm_router import build_agent_llm_router

    path = tmp_path / "usage.jsonl"
    monkeypatch.setenv(TELEMETRY_ENV, str(path))
    calls = []

    class Host:
        def complete_json(self, request=None, **kwargs):
            calls.append(request)
            raise TypeError("provider internals")

    with pytest.raises(TypeError, match="provider internals"):
        build_agent_llm_router(Host())({"kind": "micro"})
    assert len(calls) == 1
    assert read_usage_report(path)["calls"] == 1
