from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_context_substrate.claude_exec import ClaudeExecRuntime, claude_token_usage
from agent_context_substrate.codex_exec import CodexExecRuntime, DEFAULT_CODEX_MODEL, codex_token_usage
from agent_context_substrate.llm_runtime import LLMInputSafetyOptions, call_router_with_json_repair
from agent_context_substrate.token_telemetry import (
    TASK_FINGERPRINT_ENV,
    TELEMETRY_ENV,
    TokenAttempt,
    compare_usage_reports,
    input_hash,
    read_usage_report,
    record_injected_context,
    record_quality_result,
    telemetry_context,
    host_usage,
)


@pytest.fixture
def telemetry(tmp_path, monkeypatch):
    path = tmp_path / "private" / "usage.jsonl"
    monkeypatch.setenv(TELEMETRY_ENV, str(path))
    return path


def events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def cli(tmp_path):
    path = tmp_path / "cli.exe"
    path.write_text("")
    return str(path)


def codex_output():
    return "\n".join(
        json.dumps(e)
        for e in (
            {"type": "item.completed", "item": {"type": "agent_message", "text": '{"ok": true}'}},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7}},
        )
    )


def test_opt_in_and_privacy(telemetry, monkeypatch):
    monkeypatch.delenv(TELEMETRY_ENV)
    with TokenAttempt(provider="test", model="gpt-test", prompt="secret@example.com C:/private/key", label="wiki page"):
        pass
    assert not telemetry.exists()
    monkeypatch.setenv(TELEMETRY_ENV, str(telemetry))
    with TokenAttempt(provider="test", model="C:/private/model", prompt="secret@example.com", label="wiki page"):
        pass
    raw = telemetry.read_text()
    assert "secret@example.com" not in raw and "C:/private" not in raw
    assert events(telemetry)[0]["model"] == "unknown"
    assert len(events(telemetry)[0]["input_hash"]) == 64


def test_missing_usage_and_cache_subset(telemetry):
    with TokenAttempt(provider="test", model="m", prompt="a", label="wiki page") as a:
        a.usage({"input": 100, "cached": 40, "output": 9})
    with TokenAttempt(provider="test", model="m", prompt="b", label="wiki page"):
        pass
    report = read_usage_report(telemetry)
    row = report["groups"][0]
    assert row["input_tokens"] == 100 and row["uncached_input_tokens"] == 60
    assert row["cached_input_tokens"] == 40  # already part of the 100 input, never added again
    assert row["calls"] == 2 and row["unmetered_calls"] == 1 and row["unmetered_rate"] == 0.5
    assert row["input_tokens_measured_calls"] == 1
    assert events(telemetry)[1]["input_tokens"] is None
    assert row["latency_p95_ms"] >= row["latency_p50_ms"] >= 0


def test_codex_model_retry_includes_failed_attempt(telemetry, tmp_path):
    outputs = iter(
        (
            subprocess.CompletedProcess([], 1, "", "model not supported"),
            subprocess.CompletedProcess([], 0, codex_output(), ""),
        )
    )
    runtime = CodexExecRuntime(codex_command=cli(tmp_path), project_root=tmp_path, runner=lambda *a, **k: next(outputs))
    assert runtime.run_structured(prompt="p", schema={}, schema_filename="s.json", error_label="wiki page") == {
        "ok": True
    }
    first, second = events(telemetry)
    assert first["model"] == DEFAULT_CODEX_MODEL and first["status"] == "error"
    assert first["input_tokens"] is None
    assert second["model"] == "unknown" and second["fallback"] and second["retry"] and second["attempt"] == 2
    assert read_usage_report(telemetry)["calls"] == 2


def test_timeout_is_unmetered_failure(telemetry, tmp_path):
    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("cli", 1)

    runtime = ClaudeExecRuntime(claude_command=cli(tmp_path), project_root=tmp_path, runner=timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        runtime.run_structured(prompt="p", schema={}, error_label="wiki check")
    row = read_usage_report(telemetry)["groups"][0]
    assert row["failures"] == row["unmetered_calls"] == row["calls"] == 1


def test_failed_claude_keeps_usage(telemetry, tmp_path):
    payload = {
        "is_error": True,
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 20,
            "cache_read_input_tokens": 30,
            "output_tokens": 4,
        },
    }
    runtime = ClaudeExecRuntime(
        claude_command=cli(tmp_path),
        project_root=tmp_path,
        runner=lambda *a, **k: subprocess.CompletedProcess([], 1, json.dumps(payload), ""),
    )
    with pytest.raises(RuntimeError):
        runtime.run_structured(prompt="p", schema={}, error_label="wiki check")
    event = events(telemetry)[0]
    assert event["status"] == "error" and event["input_tokens"] == 60 and event["cached_input_tokens"] == 30


def test_json_repair_attempts_preserve_stage(telemetry):
    responses = iter(("not-json", '{"ok": true}'))
    result = call_router_with_json_repair(
        router=lambda r: next(responses),
        request={"kind": "summary-judge", "schema_version": "v2"},
        safety=LLMInputSafetyOptions(),
        error_label="judge",
    )
    assert result == {"ok": True}
    first, second = events(telemetry)
    assert first["status"] == "error"
    assert first["stage"] == second["stage"] == "summary_judge"
    assert second["retry"] and second["fallback"] and second["attempt"] == 2
    assert first["input_hash"] != second["input_hash"]
    assert first["prompt_version"] == "v2"


def test_router_cli_does_not_double_count(telemetry, tmp_path):
    runtime = CodexExecRuntime(
        codex_command=cli(tmp_path),
        project_root=tmp_path,
        runner=lambda *a, **k: subprocess.CompletedProcess([], 0, codex_output(), ""),
    )
    call_router_with_json_repair(
        router=lambda r: runtime.run_structured(
            prompt=str(r), schema={}, schema_filename="s.json", error_label="summarizer"
        ),
        request={"kind": "micro"},
        safety=LLMInputSafetyOptions(),
        error_label="micro",
    )
    assert len(events(telemetry)) == 1
    assert events(telemetry)[0]["provider"] == "codex" and events(telemetry)[0]["stage"] == "summary_micro"


def test_injected_context_separate_and_corrupt_record(telemetry):
    record_injected_context("12345")
    with telemetry.open("a") as stream:
        stream.write("interrupted JSON\n")
    report = read_usage_report(telemetry)
    assert report["calls"] == 0 and report["invalid_records"] == 1
    assert report["injected_context"]["estimated_tokens"] == 2
    assert report["injected_context"]["included_in_llm_usage"] is False
    assert "12345" not in telemetry.read_text()


def test_missing_cli_usage_is_not_zero():
    assert claude_token_usage({}) == {}
    assert claude_token_usage({"usage": {"output_tokens": 0}}) == {"output": 0}
    assert codex_token_usage("") == {}
    assert host_usage(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=20, completion_tokens=3))) == {
        "input": 20,
        "cached": None,
        "output": 3,
    }


def test_multiple_turn_usage_is_summed():
    stdout = "\n".join(
        json.dumps({"type": "turn.completed", "usage": usage})
        for usage in (
            {"input_tokens": 20, "cached_input_tokens": 10, "output_tokens": 3},
            {"input_tokens": 50, "cached_input_tokens": 30, "output_tokens": 4},
        )
    )
    assert codex_token_usage(stdout) == {"input": 70, "cached": 40, "output": 7}


@pytest.mark.parametrize("unmetered_turn", [{}, {"usage": None}, {"usage": "missing"}])
def test_unmetered_turn_does_not_look_like_a_complete_run(unmetered_turn):
    stdout = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "turn.completed", "usage": {"input_tokens": 20, "cached_input_tokens": 10, "output_tokens": 3}},
            {"type": "turn.completed", **unmetered_turn},
        )
    )
    assert codex_token_usage(stdout) == {}


def test_impossible_turn_cache_usage_cannot_be_hidden_by_another_turn():
    stdout = "\n".join(
        json.dumps({"type": "turn.completed", "usage": usage})
        for usage in (
            {"input_tokens": 20, "cached_input_tokens": 25, "output_tokens": 3},
            {"input_tokens": 50, "cached_input_tokens": 30, "output_tokens": 4},
        )
    )
    assert codex_token_usage(stdout) == {"input": 70, "output": 7}


@pytest.mark.parametrize("terminal", [{"type": "turn.failed"}, {"type": "turn.started"}])
def test_incomplete_codex_turn_is_visible_but_prevents_cost_adoption(telemetry, tmp_path, terminal):
    baseline = tmp_path / "baseline.jsonl"
    attempt, verdict = _reviewed_attempt(200)
    fingerprint = input_hash("fixed work")
    _write_records(baseline, dict(attempt, task_fingerprint=fingerprint), dict(verdict, task_fingerprint=fingerprint))
    stdout = codex_output() + "\n" + json.dumps(terminal)
    runtime = CodexExecRuntime(
        codex_command=cli(tmp_path),
        model="m",
        project_root=tmp_path,
        runner=lambda *a, **k: subprocess.CompletedProcess([], 1, stdout, "synthetic failure"),
    )
    assert codex_token_usage(stdout) == {}
    with telemetry_context(task_id="task", task_fingerprint=fingerprint):
        with pytest.raises(RuntimeError, match="synthetic failure"):
            runtime.run_structured(prompt="p", schema={}, schema_filename="s.json", error_label="wiki evidence")
        with TokenAttempt(provider="codex", model="m", prompt="retry", label="wiki evidence") as retry:
            retry.usage({"input": 20, "cached": 0, "output": 2})
        record_quality_result(task_id="task", quality_version="review-v1", passed=True)
    prices = {"input": 1, "cached": 1, "output": 1}
    rates = {"currency": "USD", "models": {"demo/m": prices, "codex/m": prices}}
    report = read_usage_report(telemetry, baseline_path=baseline, rates=rates)
    assert report["totals"]["input_tokens"] == 120
    assert report["totals"]["input_tokens_measured_calls"] == 1
    assert report["totals"]["unmetered_calls"] == 1
    assert report["comparison"]["task_identity_matched"] is True
    assert report["comparison"]["fully_metered_input"] is False
    assert report["comparison"]["cost_adoption_status"] == "unmeasured"


@pytest.mark.parametrize("cache_creation", [0, 70, None])
def test_claude_simple_rates_require_observed_zero_cache_creation(telemetry, tmp_path, cache_creation):
    baseline = tmp_path / "baseline.jsonl"
    attempt, verdict = _reviewed_attempt(100)
    fingerprint = input_hash("fixed work")
    _write_records(
        baseline,
        dict(attempt, provider="claude", cache_creation_input_tokens=0, task_fingerprint=fingerprint),
        dict(verdict, task_fingerprint=fingerprint),
    )
    with telemetry_context(task_id="task", task_fingerprint=fingerprint):
        usage = {
            "input_tokens": 70 - (cache_creation or 0),
            "cache_creation_input_tokens": cache_creation or 0,
            "cache_read_input_tokens": 0,
            "output_tokens": 2,
        }
        with TokenAttempt(provider="claude", model="m", prompt="p", label="wiki evidence") as attempt:
            counts = claude_token_usage({"usage": usage})
            if cache_creation is None:
                counts.pop("cache_creation")
            attempt.usage(counts)
        record_quality_result(task_id="task", quality_version="review-v1", passed=True)
    rates = {"currency": "USD", "models": {"claude/m": {"input": 1, "cached": 1, "output": 1}}}
    report = read_usage_report(telemetry, baseline_path=baseline, rates=rates)
    assert report["totals"]["uncached_input_tokens"] == 70
    assert report["groups"][0]["cache_creation_input_tokens"] == cache_creation
    assert report["comparison"]["meets_25_percent_input_reduction"] is True
    assert report["comparison"]["total_cost_nonincrease"] is (True if cache_creation == 0 else None)
    assert report["comparison"]["cost_adoption_status"] == ("passed" if cache_creation == 0 else "unmeasured")


def test_unwritable_telemetry_does_not_break_call(tmp_path, monkeypatch):
    monkeypatch.setenv(TELEMETRY_ENV, str(tmp_path))
    with TokenAttempt(provider="test", model="m", prompt="p", label="wiki page"):
        pass


def test_provider_decode_error_is_not_mistaken_for_a_malformed_reply(telemetry):
    def fail(_):
        raise json.JSONDecodeError("upstream", "", 0)

    with pytest.raises(json.JSONDecodeError, match="upstream"):
        call_router_with_json_repair(
            router=fail, request={"kind": "micro"}, safety=LLMInputSafetyOptions(), error_label="micro"
        )
    assert [e["status"] for e in events(telemetry)] == ["error"]


def test_summary_prompt_version_matches_telemetry(telemetry, monkeypatch):
    from agent_context_substrate.summarizer_backends import CodexCliSummarizerBackend, cli_prompt_version

    backend = CodexCliSummarizerBackend()

    def invoke(prompt, schema, name):
        with TokenAttempt(provider="codex", model="test", prompt=prompt, schema=schema, label=name):
            return {"metadata": {"prompt_version": None}}

    monkeypatch.setattr(backend, "_run_structured", invoke)
    result = backend._run_codex_exec(kind="micro", request={"kind": "micro"}, schema={})
    assert result["metadata"]["prompt_version"] == events(telemetry)[0]["prompt_version"] == cli_prompt_version("micro")


def test_partial_wiki_counts_are_not_displayed_as_total():
    from agent_context_substrate.structured_llm import LLMUsage

    usage = LLMUsage()
    usage.add("read", "model", {"input": 42, "output": 12})
    usage.add("read", "model", {"input": 3, "output": 2, "cached": 0})
    assert "input=45 cached=unknown(1/2 missing) output=14" in usage.lines()[0]


def test_auto_fallback_stage_and_tokens(telemetry, tmp_path, monkeypatch):
    from agent_context_substrate.structured_llm import build_structured_llm
    import agent_context_substrate.codex_exec as codex_exec
    import agent_context_substrate.claude_exec as claude_exec

    command = cli(tmp_path)
    monkeypatch.setattr("agent_context_substrate.query_expansion._installed_claude_settings", dict)

    def run(args, **kwargs):
        if "exec" in args:
            return subprocess.CompletedProcess(args, 1, "", "usage limit")
        return subprocess.CompletedProcess(
            args,
            0,
            json.dumps(
                {
                    "structured_output": {"ok": True},
                    "usage": {
                        "input_tokens": 10,
                        "cache_creation_input_tokens": 20,
                        "cache_read_input_tokens": 30,
                        "output_tokens": 2,
                    },
                }
            ),
            "",
        )

    monkeypatch.setattr(codex_exec.subprocess, "run", run)
    monkeypatch.setattr(claude_exec.subprocess, "run", run)
    worker = build_structured_llm(mode="auto", project_root=tmp_path, codex_command=command, claude_command=command)
    for label, stage in [("wiki evidence", "wiki_read"), ("wiki page", "wiki_write"), ("wiki check", "wiki_check")]:
        assert worker("p", {}, label) == {"ok": True}
        first, second = events(telemetry)[-2:]
        assert first["stage"] == second["stage"] == stage
        assert first["status"] == "error" and second["fallback"] and second["attempt"] == 2
        assert second["input_tokens"] == 60
    assert read_usage_report(telemetry)["calls"] == 6


def test_host_envelope_keeps_model_and_usage(telemetry):
    from agent_context_substrate.agent_llm_router import build_agent_llm_router

    class Host:
        def complete_json(self, request):
            return {
                "json": {"ok": True},
                "model": "gpt-test",
                "usage": {"prompt_tokens": 20, "prompt_tokens_details": {"cached_tokens": 5}, "completion_tokens": 3},
            }

    router = build_agent_llm_router(Host())
    result = call_router_with_json_repair(
        router=router, request={"kind": "unit"}, safety=LLMInputSafetyOptions(), error_label="unit"
    )
    assert result == {"ok": True}
    assert len(events(telemetry)) == 1
    event = events(telemetry)[0]
    assert event["model"] == "gpt-test" and event["input_tokens"] == 20 and event["cached_input_tokens"] == 5
    assert event["stage"] == "summary_unit"


def test_query_expansion_has_own_stage(telemetry, tmp_path, monkeypatch):
    from agent_context_substrate.query_expansion import build_cli_query_expander

    monkeypatch.setattr(
        "agent_context_substrate.codex_exec.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, '{"queries": ["other"]}', ""),
    )
    expander = build_cli_query_expander(mode="codex-cli", project_root=tmp_path, codex_command=cli(tmp_path))
    assert expander("query") == ["other"]
    assert events(telemetry)[0]["stage"] == "query_expansion"


def test_bad_structured_output_is_failed(telemetry, tmp_path):
    worker = CodexExecRuntime(
        codex_command=cli(tmp_path),
        project_root=tmp_path,
        runner=lambda *a, **k: subprocess.CompletedProcess([], 0, "not json", ""),
    )
    with pytest.raises(ValueError):
        worker.run_structured(prompt="p", schema={}, schema_filename="s.json", error_label="wiki check")
    assert events(telemetry)[0]["status"] == "error"


def _reviewed_attempt(input_tokens):
    task_hash = input_hash("task")
    attempt = {
        "schema_version": 1,
        "kind": "llm_attempt",
        "task_hash": task_hash,
        "provider": "demo",
        "model": "m",
        "stage": "wiki_write",
        "input_tokens": input_tokens,
        "cached_input_tokens": 0,
        "output_tokens": 2,
    }
    verdict = {
        "schema_version": 1,
        "kind": "quality_result",
        "task_hash": task_hash,
        "cohort": "default",
        "quality_version": "review-v1",
        "passed": True,
    }
    return attempt, verdict


def _write_records(path, *records):
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")


def test_comparison_requires_review_after_the_last_attempt(tmp_path):
    baseline, candidate = tmp_path / "baseline.jsonl", tmp_path / "candidate.jsonl"
    _write_records(baseline, *_reviewed_attempt(100))
    attempt, verdict = _reviewed_attempt(40)
    retry = dict(attempt, input_tokens=20, retry=True)
    _write_records(candidate, attempt, verdict, retry)
    comparison = read_usage_report(candidate, baseline_path=baseline)["comparison"]
    assert comparison["successful_tasks"] == 0
    assert comparison["quality_equivalent"] is False
    assert comparison["meets_25_percent_input_reduction"] is None

    _write_records(candidate, attempt, verdict, retry, verdict)
    comparison = read_usage_report(candidate, baseline_path=baseline)["comparison"]
    assert comparison["successful_tasks"] == 1
    assert comparison["candidate_uncached_input_per_success"] == 60
    assert comparison["meets_25_percent_input_reduction"] is True


@pytest.mark.parametrize(
    ("attempts", "verdict", "tokens", "output", "priced", "identity", "adoption"),
    [
        (["a"], "a", 75, 2, True, True, "passed"),
        (["a"], "a", 76, 2, True, True, "failed"),
        (["a"], "a", 50, 100, True, True, "failed"),
        (["a"], "a", 50, 2, False, True, "unmeasured"),
        (["b"], "b", 50, 2, True, False, "unmeasured"),
        (["a"], "b", 50, 2, True, False, "unmeasured"),
        (["a", "b"], "a", 20, 2, True, None, "unmeasured"),
        (["a", None], "a", 20, 2, True, None, "unmeasured"),
        ([None], None, 50, 2, True, None, "unmeasured"),
    ],
)
def test_cost_adoption_requires_a_matched_fingerprint_at_both_thresholds(
    tmp_path, attempts, verdict, tokens, output, priced, identity, adoption
):
    baseline, candidate = tmp_path / "baseline.jsonl", tmp_path / "candidate.jsonl"
    _write_records(baseline, *(dict(record, task_fingerprint=input_hash("a")) for record in _reviewed_attempt(100)))
    candidate_attempt, candidate_verdict = _reviewed_attempt(tokens)
    _write_records(
        candidate,
        *(
            dict(candidate_attempt, output_tokens=output, task_fingerprint=input_hash(value) if value else None)
            for value in attempts
        ),
        dict(candidate_verdict, task_fingerprint=input_hash(verdict) if verdict else None),
    )
    rates = {"currency": "USD", "models": {"demo/m": {"input": 5, "cached": 1, "output": 5}}} if priced else None
    comparison = read_usage_report(candidate, baseline_path=baseline, rates=rates)["comparison"]
    assert comparison["quality_equivalent"] is True
    assert comparison["task_identity_matched"] is identity
    assert comparison["cost_adoption_status"] == adoption
    assert comparison["meets_25_percent_input_reduction"] is (tokens * len(attempts) <= 75)


def test_legacy_report_without_task_fingerprints_keeps_observations(tmp_path):
    path = tmp_path / "usage.jsonl"
    _write_records(path, *_reviewed_attempt(100))
    report = read_usage_report(path)
    report["totals"].pop("task_fingerprints")
    report["quality"].pop("task_fingerprints")
    comparison = compare_usage_reports(report, report)
    assert comparison["successful_tasks"] == 1
    assert comparison["task_identity_matched"] is None
    assert comparison["cost_adoption_status"] == "unmeasured"


def test_fixed_input_fingerprint_is_recorded_for_attempt_and_verdict(telemetry, monkeypatch):
    fingerprint = input_hash("fixed task input")
    monkeypatch.setenv("ACS_TELEMETRY_TASK_ID", "task")
    monkeypatch.setenv(TASK_FINGERPRINT_ENV, fingerprint.upper())
    with TokenAttempt(provider="demo", model="m", prompt="optimized prompt", label="wiki evidence"):
        pass
    record_quality_result(task_id="task", quality_version="review-v1", passed=True)
    attempt, verdict = events(telemetry)
    assert attempt["task_fingerprint"] == verdict["task_fingerprint"] == fingerprint
    assert attempt["input_hash"] != fingerprint

    with telemetry_context(task_id="task", task_fingerprint="unsafe value"):
        with TokenAttempt(provider="demo", model="m", prompt="another prompt", label="wiki evidence"):
            pass
        with pytest.raises(ValueError, match="task fingerprint"):
            record_quality_result(task_id="task", quality_version="review-v1", passed=True)
    assert "task_fingerprint" not in events(telemetry)[-1]
    assert "unsafe value" not in telemetry.read_text()


@pytest.mark.parametrize("extra_verdict", [{"quality_version": "review-v2"}, {"cohort": "other"}])
def test_same_task_cannot_supply_two_active_verdicts(tmp_path, extra_verdict):
    baseline, candidate = tmp_path / "baseline.jsonl", tmp_path / "candidate.jsonl"
    for path, input_tokens in [(baseline, 100), (candidate, 50)]:
        attempt, verdict = _reviewed_attempt(input_tokens)
        _write_records(path, attempt, verdict, dict(verdict, **extra_verdict))
    report = read_usage_report(candidate, baseline_path=baseline)
    assert report["quality"]["evaluated"] == 2
    assert report["comparison"]["successful_tasks"] == 0
    assert report["comparison"]["meets_25_percent_input_reduction"] is None


def test_quality_versions_must_match_and_be_valid(tmp_path):
    baseline, candidate = tmp_path / "baseline.jsonl", tmp_path / "candidate.jsonl"
    _write_records(baseline, *_reviewed_attempt(100))
    attempt, verdict = _reviewed_attempt(50)
    _write_records(candidate, attempt, dict(verdict, quality_version="review-v2"))
    assert read_usage_report(candidate, baseline_path=baseline)["comparison"]["quality_equivalent"] is False

    _write_records(candidate, attempt, verdict, dict(verdict, passed="yes"))
    report = read_usage_report(candidate, baseline_path=baseline)
    assert report["invalid_records"] == 1
    assert report["comparison"]["meets_25_percent_input_reduction"] is None


def test_invalid_quality_label_is_rejected_before_writing(telemetry):
    with pytest.raises(ValueError, match="quality version"):
        record_quality_result(task_id="task", passed=True, quality_version="review / invalid")
    assert not telemetry.exists()


def test_token_quality_reports_failed_verdict_writes(telemetry, monkeypatch, capsys):
    from agent_context_substrate.cli import main

    record_quality_result(task_id="task", quality_version="review-v1", passed=True)
    original_open = Path.open

    def open_without_append(path, mode="r", *args, **kwargs):
        if path == telemetry and mode == "a":
            raise PermissionError("cannot append verdict")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_without_append)
    with pytest.raises(SystemExit, match="token-quality: cannot append verdict"):
        main(["token-quality", "--task-id", "task", "--quality-version", "review-v1", "--verdict", "fail"])
    assert capsys.readouterr().out == ""
    assert [event["passed"] for event in events(telemetry)] == [True]


def test_contradictory_cache_count_is_unmetered_in_report_and_comparison(tmp_path):
    baseline, candidate = tmp_path / "baseline.jsonl", tmp_path / "candidate.jsonl"
    _write_records(baseline, *_reviewed_attempt(100))
    attempt, verdict = _reviewed_attempt(50)
    _write_records(candidate, dict(attempt, cached_input_tokens=51), verdict)
    report = read_usage_report(candidate, baseline_path=baseline)
    for counts in (report["totals"], report["groups"][0]):
        assert counts["input_tokens"] == 50
        assert counts["cached_input_tokens"] is None
        assert counts["unmetered_calls"] == 1
    assert report["comparison"]["fully_metered_input"] is False
    assert report["comparison"]["meets_25_percent_input_reduction"] is None


def test_cost_comparison_requires_valid_same_currency_and_complete_usage(tmp_path):
    baseline, candidate = tmp_path / "baseline.jsonl", tmp_path / "candidate.jsonl"
    _write_records(baseline, *_reviewed_attempt(100))
    attempt, verdict = _reviewed_attempt(50)
    _write_records(candidate, attempt, verdict)
    rates = {"currency": "USD", "models": {"demo/m": {"input": 5, "cached": 1, "output": 5}}}
    before = read_usage_report(baseline, rates=rates)
    after = read_usage_report(candidate, rates=rates)
    assert compare_usage_reports(before, after)["total_cost_nonincrease"] is True

    other_currency = read_usage_report(candidate, rates=dict(rates, currency="EUR"))
    assert compare_usage_reports(before, other_currency)["total_cost_nonincrease"] is None
    nonfinite = dict(after, cost={"currency": "USD", "total": float("inf")})
    assert compare_usage_reports(nonfinite, nonfinite)["total_cost_nonincrease"] is None
    assert compare_usage_reports(before, dict(after, cost={"total": 0}))["total_cost_nonincrease"] is None
    incomplete_input = dict(after, totals=dict(after["totals"], uncached_input_tokens=None))
    assert compare_usage_reports(before, incomplete_input)["meets_25_percent_input_reduction"] is None

    overflow_rates = dict(rates, models={"demo/m": {"input": 1e308, "cached": 1, "output": 5}})
    result = read_usage_report(candidate, baseline_path=baseline, rates=overflow_rates)["comparison"]
    assert result["baseline_cost"]["total"] is None
    assert result["total_cost_nonincrease"] is None

    _write_records(candidate, dict(attempt, output_tokens=None), verdict)
    result = read_usage_report(candidate, baseline_path=baseline, rates=rates)["comparison"]
    assert result["meets_25_percent_input_reduction"] is True
    assert result["total_cost_nonincrease"] is None


def test_budget_window_cannot_ignore_unplaced_usage(tmp_path):
    path = tmp_path / "usage.jsonl"
    now = datetime(2026, 12, 26, tzinfo=timezone.utc)
    attempt, _ = _reviewed_attempt(100)
    week = [dict(attempt, timestamp=(now - timedelta(days=i)).isoformat()) for i in range(1, 8)]
    older = dict(attempt, schema_version=2, timestamp=(now - timedelta(days=8)).isoformat())
    _write_records(path, *week, older)
    budget = read_usage_report(path, now=now)["budget_recommendations"]
    assert budget["status"] == "ready"
    assert budget["unclassified_usage_records"] == 0

    recent = dict(older, timestamp=week[0]["timestamp"])
    _write_records(path, *week, recent)
    budget = read_usage_report(path, now=now)["budget_recommendations"]
    assert budget["status"] == "insufficient-measured-seven-day-window"
    assert budget["unclassified_usage_records"] == 1

    undated = dict(attempt, timestamp="undated")
    _write_records(path, *week, undated)
    with path.open("ab") as stream:
        stream.write(b"\xff interrupted line\n")
    budget = read_usage_report(path, now=now)["budget_recommendations"]
    assert budget["status"] == "insufficient-measured-seven-day-window"
    assert budget["daily_input_tokens"] is None
    assert budget["invalid_timestamps"] == 1
    assert budget["unclassified_usage_records"] == 1
