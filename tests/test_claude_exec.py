from __future__ import annotations

from argparse import Namespace
from pathlib import Path
import json
import os
import subprocess
import sys

import pytest

import agent_context_substrate.summarizer_backends as summarizer_backends
import agent_context_substrate.wiki_write_judge as wiki_write_judge
from agent_context_substrate.claude_exec import CLAUDE_CLI_ENV, ClaudeExecRuntime, resolve_claude_command
from agent_context_substrate.commands.claude import handle_setup_claude_command
from agent_context_substrate.evidence import build_micro_evidence_bundle
from agent_context_substrate.summarizer_backends import get_summarizer_backend
from agent_context_substrate.wiki_write_judge import (
    ClaudeCliWikiWriteJudgeRouter,
    CodexCliWikiWriteJudgeRouter,
    FallbackJudgeRouter,
    build_cli_judge_router,
)


def _fake_cli(tmp_path: Path, name: str = "claude.exe") -> Path:
    path = tmp_path / name
    path.write_text("", encoding="utf-8")
    return path


def _result(stdout: dict[str, object], returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["claude"], returncode, stdout=json.dumps(stdout), stderr="")


def _raw_bundle() -> dict:
    return {
        "session": {"id": "session-claude", "source": "claude-code", "title": "Claude backend"},
        "messages": [
            {"id": 1, "role": "user", "content": "Summarize README.md changes"},
            {"id": 2, "role": "assistant", "content": "Done.\n- Updated README.md"},
        ],
    }


def _micro_payload(evidence) -> dict[str, object]:
    return {
        "micro_id": evidence.micro_id,
        "session_id": evidence.session_id,
        "message_ids": list(evidence.message_ids),
        "recovery_summary": "claude recovery",
        "knowledge_summary": "claude knowledge",
        "retrieval_summary": "claude retrieval " + " ".join(evidence.files),
        "user_intent": "intent",
        "assistant_outcome": "outcome",
        "decisions": [],
        "claims": [],
        "action_items": [],
        "open_questions": [],
        "files": list(evidence.files),
        "entities": [],
        "concepts": [],
        "metadata": {
            "mode": "claude-cli",
            "schema_version": "micro_summary_v2",
            "prompt_version": "test",
            "model": None,
            "input_hash": "sha256:test",
            "created_at": "2026-12-18T00:00:00+00:00",
            "confidence": 0.9,
        },
    }


def test_runtime_runs_tool_less_hook_less_print_mode_with_prompt_on_stdin(tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []
    cli = _fake_cli(tmp_path)

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return _result({"type": "result", "is_error": False, "result": "", "structured_output": {"decision": "ok"}})

    runtime = ClaudeExecRuntime(claude_command=str(cli), project_root=tmp_path, timeout_seconds=17, runner=runner)
    schema = {"type": "object", "required": ["decision"]}

    assert runtime.run_structured(prompt="긴 요청 " * 10, schema=schema, error_label="w") == {"decision": "ok"}

    command, kwargs = calls[0]
    assert command[:4] == [str(cli), "-p", "--output-format", "json"]
    assert command[command.index("--tools") + 1] == ""
    assert json.loads(command[command.index("--settings") + 1]) == {"disableAllHooks": True}
    assert json.loads(command[command.index("--json-schema") + 1]) == schema
    assert command[command.index("--model") + 1] == "sonnet"
    for flag in ("--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands", "--system-prompt"):
        assert flag in command
    assert "긴 요청" not in " ".join(command)  # the prompt goes through stdin
    assert kwargs["input"].startswith("긴 요청")
    assert kwargs["timeout"] == 17 and kwargs["shell"] is False
    assert kwargs["env"]["AGENT_CONTEXT_SUBSTRATE_CLAUDE_WORKER"] == "1"


def test_runtime_parses_json_result_text_and_reports_cli_errors(tmp_path: Path) -> None:
    cli = _fake_cli(tmp_path)
    replies = iter(
        [
            _result({"type": "result", "is_error": False, "result": '{"decision": "approved"}'}),
            _result({"type": "result", "is_error": True, "result": "Not logged in · Please run /login"}, returncode=1),
            subprocess.CompletedProcess(["claude"], 2, stdout="", stderr="boom"),
        ]
    )
    runtime = ClaudeExecRuntime(claude_command=str(cli), project_root=tmp_path, runner=lambda *a, **k: next(replies))

    assert runtime.run_structured(prompt="x", schema={}, error_label="w") == {"decision": "approved"}
    with pytest.raises(RuntimeError, match="Not logged in"):
        runtime.run_structured(prompt="x", schema={}, error_label="w")
    with pytest.raises(RuntimeError, match="exit_code=2: boom"):
        runtime.run_structured(prompt="x", schema={}, error_label="w")


def test_resolve_claude_command_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = _fake_cli(tmp_path, "explicit.exe")
    from_env = _fake_cli(tmp_path, "env.exe")
    monkeypatch.setenv(CLAUDE_CLI_ENV, str(from_env))

    assert resolve_claude_command(str(explicit)) == str(explicit)
    assert resolve_claude_command(None) == str(from_env)
    monkeypatch.delenv(CLAUDE_CLI_ENV)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert resolve_claude_command(str(tmp_path / "missing.exe")) is None


def _patch_claude(monkeypatch: pytest.MonkeyPatch, reply) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return reply(command, kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_auto_summary_prefers_claude_code_for_claude_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    evidence = build_micro_evidence_bundle(raw_bundle=_raw_bundle(), micro_id="micro-claude")
    cli = _fake_cli(tmp_path)
    monkeypatch.setattr(summarizer_backends, "_codex_cli_available", lambda command=None: False)
    calls = _patch_claude(
        monkeypatch,
        lambda command, kwargs: _result({"type": "result", "is_error": False, "structured_output": _micro_payload(evidence)}),
    )
    backend = get_summarizer_backend(
        "auto",
        routing_hints={"llm_cli": "claude", "claude_cli_command": str(cli), "codex_project_root": str(tmp_path)},
    )

    summary = backend.summarize_micro(evidence, schema_version="micro_summary_v2")

    assert summary.recovery_summary == "claude recovery"
    assert summary.metadata.fallback_from is None
    assert calls and calls[0][0] == str(cli)


def test_auto_summary_falls_back_from_claude_to_codex_then_heuristic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = build_micro_evidence_bundle(raw_bundle=_raw_bundle(), micro_id="micro-fallback")
    cli = _fake_cli(tmp_path)
    monkeypatch.setattr(summarizer_backends, "_codex_cli_available", lambda command=None: True)
    codex_requests: list[str] = []

    def fake_codex(self, **kwargs):
        codex_requests.append(kwargs["kind"])
        raise RuntimeError("codex worker failed")

    monkeypatch.setattr(summarizer_backends.CodexCliSummarizerBackend, "_run_codex_exec", fake_codex)
    monkeypatch.setattr(
        summarizer_backends.ClaudeCliSummarizerBackend,
        "_run_codex_exec",
        lambda self, **kwargs: (_ for _ in ()).throw(RuntimeError("Not logged in")),
    )
    backend = get_summarizer_backend(
        "auto",
        routing_hints={"llm_cli": "claude", "claude_cli_command": str(cli), "codex_project_root": str(tmp_path)},
    )

    summary = backend.summarize_micro(evidence, schema_version="micro_summary_v2")

    assert codex_requests == ["micro"]  # Claude failed first, then Codex was tried
    assert summary.metadata.mode == "heuristic"


def test_auto_summary_without_claude_preference_keeps_codex_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    evidence = build_micro_evidence_bundle(raw_bundle=_raw_bundle(), micro_id="micro-codex-only")
    monkeypatch.setattr(summarizer_backends, "_codex_cli_available", lambda command=None: False)
    _patch_claude(monkeypatch, lambda command, kwargs: pytest.fail("claude must not run without llm_cli=claude"))
    backend = get_summarizer_backend(
        "auto", routing_hints={"claude_cli_command": str(_fake_cli(tmp_path)), "codex_project_root": str(tmp_path)}
    )

    summary = backend.summarize_micro(evidence, schema_version="micro_summary_v2")

    assert summary.metadata.fallback_reason == "codex_cli_unavailable"


def test_explicit_claude_cli_summary_mode(tmp_path: Path) -> None:
    backend = get_summarizer_backend("claude-cli", routing_hints={"codex_project_root": str(tmp_path)})
    assert backend.name == "claude-cli"


def test_auto_judge_tries_claude_then_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _fake_cli(tmp_path)
    monkeypatch.setattr(wiki_write_judge, "resolve_codex_command", lambda command=None: "codex.exe")
    hints = {"llm_cli": "claude", "claude_cli_command": str(cli), "codex_project_root": str(tmp_path)}

    router = build_cli_judge_router(mode="auto", routing_hints=hints, llm_safety=None)

    assert isinstance(router, FallbackJudgeRouter)
    assert [type(r) for r in router.routers] == [ClaudeCliWikiWriteJudgeRouter, CodexCliWikiWriteJudgeRouter]
    assert isinstance(build_cli_judge_router(mode="auto", routing_hints={}, llm_safety=None), CodexCliWikiWriteJudgeRouter)
    assert isinstance(build_cli_judge_router(mode="claude-cli", routing_hints=hints, llm_safety=None), ClaudeCliWikiWriteJudgeRouter)

    def failing(request):
        raise RuntimeError("Not logged in")

    chained = FallbackJudgeRouter([failing, lambda request: {"decision": "skip"}])
    assert chained({}) == {"decision": "skip"}
    with pytest.raises(RuntimeError, match="Not logged in"):
        FallbackJudgeRouter([failing])({})


def test_setup_claude_records_claude_cli_preference(tmp_path: Path, capsys) -> None:
    cli = _fake_cli(tmp_path)
    config_path = tmp_path / "config.json"
    args = Namespace(
        config=str(config_path), claude_home=str(tmp_path / ".claude"), project_root=str(tmp_path / "project"),
        from_codex="off", codex_home=None, wiki_root=None, python_executable="python", yes=True,
        claude_cli_command=str(cli),
    )

    assert handle_setup_claude_command(args=args) == 0

    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert (config["llm_cli"], config["claude_cli_command"]) == ("claude", str(cli))
    assert "warning=" not in capsys.readouterr().out


def test_plugin_hook_is_inert_inside_the_acs_claude_worker(tmp_path: Path) -> None:
    from importlib.resources import files

    script = Path(str(files("agent_context_substrate"))) / (
        "assets/claude_plugin/agent-context-substrate/hooks/claude_stop_finalize.py"
    )
    env = dict(os.environ, AGENT_CONTEXT_SUBSTRATE_CLAUDE_WORKER="1", ACS_CLAUDE_CONFIG=str(tmp_path / "missing.json"))
    completed = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps({"session_id": "s", "transcript_path": "t", "stop_hook_active": False}).encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout.strip() == b""  # without the guard it would report the missing config


def test_stop_hook_forwards_claude_llm_settings_to_finalize() -> None:
    from agent_context_substrate.claude_hook import _append_claude_llm_args

    command: list[str] = []
    _append_claude_llm_args(command, {"llm_cli": "claude", "claude_cli_command": "C:/bin/claude.exe", "claude_model": ""})

    assert command == ["--llm-cli", "claude", "--claude-cli-command", "C:/bin/claude.exe"]


def test_worker_env_drops_inherited_claude_session_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_context_substrate.claude_exec import claude_exec_environment

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")

    env = claude_exec_environment()

    assert "CLAUDECODE" not in env and "CLAUDE_CODE_ENTRYPOINT" not in env
    assert env["AGENT_CONTEXT_SUBSTRATE_CLAUDE_WORKER"] == "1"


def test_claude_summary_schema_names_claude_cli_as_the_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    evidence = build_micro_evidence_bundle(raw_bundle=_raw_bundle(), micro_id="micro-schema")
    schemas: list[dict] = []

    def fake_run(command, **kwargs):
        schemas.append(json.loads(command[command.index("--json-schema") + 1]))
        return _result({"type": "result", "is_error": False, "structured_output": _micro_payload(evidence)})

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = get_summarizer_backend(
        "claude-cli", routing_hints={"claude_cli_command": str(_fake_cli(tmp_path)), "codex_project_root": str(tmp_path)}
    )

    summary = backend.summarize_micro(evidence, schema_version="micro_summary_v2")

    assert schemas[0]["properties"]["metadata"]["properties"]["mode"]["enum"] == ["claude-cli"]
    assert summary.metadata.mode == "claude-cli"
    codex_schema = summarizer_backends._micro_summary_json_schema()
    assert codex_schema["properties"]["metadata"]["properties"]["mode"]["enum"] == ["codex-cli"]
