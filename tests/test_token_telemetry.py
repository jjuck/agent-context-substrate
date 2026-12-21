from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from agent_context_substrate.claude_exec import ClaudeExecRuntime, claude_token_usage
from agent_context_substrate.codex_exec import CodexExecRuntime, DEFAULT_CODEX_MODEL, codex_token_usage
from agent_context_substrate.llm_runtime import LLMInputSafetyOptions, call_router_with_json_repair
from agent_context_substrate.token_telemetry import (
    TELEMETRY_ENV,
    TokenAttempt,
    read_usage_report,
    record_injected_context,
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
