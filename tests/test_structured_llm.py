from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import agent_context_substrate.claude_exec as claude_exec
import agent_context_substrate.codex_exec as codex_exec
from agent_context_substrate.claude_exec import resolve_claude_command
from agent_context_substrate.structured_llm import (
    DEFAULT_STAGE_MODELS,
    LLMUsage,
    StageModel,
    build_structured_llm,
    parse_stage_models,
)


CODEX_OUT = "\n".join(
    json.dumps(event)
    for event in (
        {"type": "item.completed", "item": {"type": "agent_message", "text": '{"ok": true}'}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7}},
    )
)
CLAUDE_OUT = json.dumps(
    {
        "structured_output": {"ok": True},
        "usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30, "output_tokens": 5
        },
    }
)


@pytest.fixture
def cli(tmp_path: Path, monkeypatch):
    """Both CLIs installed; records the commands and answers for them."""

    commands: list[list[str]] = []
    broken: set[str] = set()

    def run(command, **_kwargs):
        commands.append(command)
        name = Path(command[0]).stem
        if name in broken:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="usage limit")
        return subprocess.CompletedProcess(command, 0, stdout=CODEX_OUT if name == "codex" else CLAUDE_OUT, stderr="")

    for name in ("codex", "claude"):
        (tmp_path / f"{name}.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(codex_exec.subprocess, "run", run)
    monkeypatch.setattr(claude_exec.subprocess, "run", run)
    # This machine's setup-claude choice must not decide the order.
    monkeypatch.setattr("agent_context_substrate.query_expansion._installed_claude_settings", dict)

    def build(mode: str, **kwargs):
        return build_structured_llm(
            mode=mode,
            project_root=tmp_path,
            codex_command=str(tmp_path / "codex.exe"),
            claude_command=str(tmp_path / "claude.exe"),
            **kwargs,
        )

    return build, commands, broken


def _option(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


@pytest.mark.parametrize(
    ("label", "model", "effort"),
    [("wiki evidence", "gpt-6.2-sol", "low"), ("wiki page", "gpt-6.2-sol", "medium"), ("wiki check", "gpt-6.2-sol", "low")],
)
def test_codex_model_per_stage(cli, label, model, effort):
    build, commands, _broken = cli
    assert build("codex-cli")("p", {"type": "object"}, label) == {"ok": True}
    assert _option(commands[0], "--model") == model
    assert f"model_reasoning_effort={effort}" in commands[0]
    assert not any("service_tier" in part for part in commands[0])


@pytest.mark.parametrize(
    ("label", "model", "effort"),
    [("wiki evidence", "haiku", "low"), ("wiki page", "sonnet", "medium"), ("wiki check", "sonnet", "low")],
)
def test_claude_model_per_stage(cli, label, model, effort):
    build, commands, _broken = cli
    assert build("claude-cli")("p", {"type": "object"}, label) == {"ok": True}
    assert _option(commands[0], "--model") == model
    assert _option(commands[0], "--effort") == effort


def test_override_fallback_and_usage(cli):
    build, commands, broken = cli
    broken.add("codex")
    usage = LLMUsage()
    models = parse_stage_models(["read:codex=default", "read:claude=opus@high"])
    call = build("auto", models=models, usage=usage)
    call("p", {"type": "object"}, "wiki evidence")
    call("p", {"type": "object"}, "wiki evidence")
    codex, claude = (next(c for c in commands if Path(c[0]).stem == name) for name in ("codex", "claude"))
    assert "--model" not in codex
    assert _option(claude, "--model") == "opus" and _option(claude, "--effort") == "high"
    assert usage.lines() == ["usage stage=read model=claude:opus@high calls=2 input=120 cached=60 output=10"]
    broken.add("claude")
    with pytest.raises(RuntimeError, match="codex: .*claude: "):
        call("p", {"type": "object"}, "wiki evidence")


def test_codex_usage_is_counted(cli):
    build, _commands, _broken = cli
    usage = LLMUsage()
    build("codex-cli", usage=usage)("p", {"type": "object"}, "wiki check")
    assert usage.lines() == ["usage stage=check model=codex:gpt-6.2-sol@low calls=1 input=100 cached=40 output=7"]


def test_stage_model_values():
    models = parse_stage_models(["write:codex=gpt-6.3-astra"])
    assert models["write", "codex"] == StageModel("gpt-6.3-astra", "medium")
    assert models["read", "codex"] == DEFAULT_STAGE_MODELS["read", "codex"]
    for bad in ("read=x", "plan:codex=x", "read:gemini=x", "read:codex=", "read:codex=x@huge"):
        with pytest.raises(ValueError, match="unusable --model"):
            parse_stage_models([bad])


def test_claude_command_survives_an_app_update(tmp_path, monkeypatch):
    monkeypatch.delenv(claude_exec.CLAUDE_CLI_ENV, raising=False)
    root = tmp_path / "Claude" / "claude-code"
    for folder in ("2.1.99/aaa", "2.1.353/bbb"):
        (root / folder).mkdir(parents=True)
        (root / folder / "claude.exe").write_text("", encoding="utf-8")
    assert resolve_claude_command(root / "2.1.352" / "gone" / "claude.exe") == str(root / "2.1.353" / "bbb" / "claude.exe")


def test_model_escalation_is_only_after_failed_validation(tmp_path, monkeypatch):
    command = tmp_path / "claude.exe"
    command.write_text("")
    monkeypatch.setattr("agent_context_substrate.query_expansion._installed_claude_settings", dict)
    seen = []

    def invoke(command, **kwargs):
        model = _option(command, "--model")
        seen.append(model)
        quote = "A grounded excerpt" if model == "sonnet" or "first passes" in kwargs["input"] else "invented quote"
        output = {"notes": [{"fact": "supported", "quote": quote, "state": "durable"}]}
        return subprocess.CompletedProcess(command, 0, json.dumps({"structured_output": output}), "")

    monkeypatch.setattr(claude_exec.subprocess, "run", invoke)
    model = build_structured_llm(mode="claude-cli", project_root=tmp_path, claude_command=command, escalate_read=True)
    model("CONVERSATION\nA grounded excerpt", {}, "wiki evidence")
    model("CONVERSATION\nA grounded excerpt first passes", {}, "wiki evidence")
    assert seen == ["haiku", "sonnet", "haiku"]
