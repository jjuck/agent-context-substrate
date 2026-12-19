import json
from pathlib import Path
import subprocess

import pytest

from agent_context_substrate.codex_exec import CodexExecRuntime


def test_codex_exec_runtime_owns_isolated_structured_execution(tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("", encoding="utf-8")

    def runner(command: list[str], **kwargs):
        calls.append((command, kwargs))
        schema_path = Path(command[command.index("--output-schema") + 1])
        assert json.loads(schema_path.read_text(encoding="utf-8"))["required"] == ["decision"]
        stdout = json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": json.dumps({"decision": "approved"})},
            }
        )
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    runtime = CodexExecRuntime(
        codex_command=str(fake_codex),
        project_root=tmp_path,
        timeout_seconds=17,
        model="gpt-test",
        runner=runner,
    )

    payload = runtime.run_structured(
        prompt="Return a decision.",
        schema={"type": "object", "required": ["decision"]},
        schema_filename="decision-schema.json",
        error_label="decision worker",
    )

    command, kwargs = calls[0]
    assert payload == {"decision": "approved"}
    assert command[:2] == [str(fake_codex), "exec"]
    assert "--ephemeral" in command
    assert "--ignore-user-config" in command
    assert "--ignore-rules" in command
    assert "approval_policy=never" in command
    assert not any("service_tier" in part for part in command)
    assert "model_reasoning_effort=low" in command
    assert "features.hooks=false" in command
    assert command[-3:-1] == ["--model", "gpt-test"]
    assert command[-1] == "Return a decision."
    assert kwargs["timeout"] == 17
    assert kwargs["shell"] is False
    assert kwargs["env"]["AGENT_CONTEXT_SUBSTRATE_CODEX_WORKER"] == "1"


def test_codex_exec_runtime_reports_nonzero_exit_with_worker_label(tmp_path: Path) -> None:
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("", encoding="utf-8")

    def runner(command: list[str], **_kwargs):
        return subprocess.CompletedProcess(command, 9, stdout="", stderr="not logged in")

    runtime = CodexExecRuntime(
        codex_command=str(fake_codex),
        project_root=tmp_path,
        runner=runner,
    )

    try:
        runtime.run_structured(
            prompt="Return JSON.",
            schema={"type": "object"},
            schema_filename="schema.json",
            error_label="summary worker",
        )
    except RuntimeError as exc:
        assert str(exc) == "summary worker failed with exit_code=9: not logged in"
    else:
        raise AssertionError("Expected CodexExecRuntime to raise RuntimeError")


def test_codex_exec_runtime_recovers_rotated_desktop_cli_path(tmp_path: Path, monkeypatch) -> None:
    local_app_data = tmp_path / "LocalAppData"
    codex_bin = local_app_data / "OpenAI" / "Codex" / "bin"
    stale_codex = codex_bin / "old-build" / "codex.exe"
    current_codex = codex_bin / "current-build" / "codex.exe"
    current_codex.parent.mkdir(parents=True)
    current_codex.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    calls: list[list[str]] = []

    def runner(command: list[str], **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="recovered", stderr="")

    runtime = CodexExecRuntime(
        codex_command=str(stale_codex),
        project_root=tmp_path / "project",
        runner=runner,
    )

    assert runtime.run_text(prompt="test", error_label="worker") == "recovered"
    assert calls[0][0] == str(current_codex)


def test_sweep_removes_only_stale_schema_only_worker_dirs(tmp_path: Path) -> None:
    import os

    from agent_context_substrate.codex_exec import sweep_stale_worker_dirs

    def worker_dir(name: str, files: dict[str, str], age: float) -> Path:
        path = tmp_path / f".acs-codex-worker-{name}"
        path.mkdir()
        for filename, text in files.items():
            (path / filename).write_text(text, encoding="utf-8")
        stamp = 1_000_000.0 - age
        os.utime(path, (stamp, stamp))
        return path

    stale = worker_dir("stale", {"micro-summary-schema.json": "{}"}, age=7 * 3600)
    empty = worker_dir("empty", {}, age=7 * 3600)
    fresh = worker_dir("fresh", {"decision-schema.json": "{}"}, age=60)
    foreign = worker_dir("foreign", {"notes.txt": "keep me"}, age=7 * 3600)
    unrelated = tmp_path / "data"
    unrelated.mkdir()

    removed = sweep_stale_worker_dirs(tmp_path, now=1_000_000.0)

    assert sorted(removed) == sorted([stale, empty])
    assert not stale.exists() and not empty.exists()
    assert fresh.exists() and foreign.exists() and unrelated.exists()


def test_structured_run_sweeps_leftovers_and_cleans_its_own_dir(tmp_path: Path) -> None:
    import os

    leftover = tmp_path / ".acs-codex-worker-old"
    leftover.mkdir()
    (leftover / "micro-summary-schema.json").write_text("{}", encoding="utf-8")
    os.utime(leftover, (1.0, 1.0))
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("", encoding="utf-8")

    def runner(command: list[str], **kwargs):
        stdout = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}})
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    runtime = CodexExecRuntime(codex_command=str(fake_codex), project_root=tmp_path, runner=runner)
    runtime.run_structured(prompt="x", schema={"type": "object"}, schema_filename="s.json", error_label="w")

    assert not list(tmp_path.glob(".acs-codex-worker-*"))


def test_codex_exec_failure_reports_the_json_error_event(tmp_path, monkeypatch) -> None:
    import subprocess

    import pytest

    from agent_context_substrate import codex_exec
    from agent_context_substrate.codex_exec import CodexExecRuntime

    # CI has no codex executable; the runner below stands in for it.
    monkeypatch.setattr(codex_exec, "resolve_codex_command", lambda configured=None: "codex")
    seen: dict[str, object] = {}

    def runner(command, **kwargs):
        seen.update(kwargs)
        stdout = "\n".join(
            [
                '{"type":"thread.started","thread_id":"t"}',
                '{"type":"error","message":"usage limit reached"}',
                '{"type":"turn.failed","error":{"message":"You hit your usage limit"}}',
            ]
        )
        return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr="Reading additional input from stdin.")

    runtime = CodexExecRuntime(codex_command="codex", project_root=tmp_path, runner=runner)
    with pytest.raises(RuntimeError, match="You hit your usage limit"):
        runtime.run_structured(prompt="p", schema={"type": "object"}, schema_filename="s.json", error_label="x")
    assert seen["stdin"] is subprocess.DEVNULL


@pytest.mark.parametrize(("model", "commands_run"), [(None, 2), ("gpt-chosen", 1)])
def test_unavailable_default_model_falls_back_to_the_cli_model(tmp_path: Path, model: str | None, commands_run: int) -> None:
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("", encoding="utf-8")
    commands: list[list[str]] = []

    def runner(command: list[str], **_kwargs):
        commands.append(command)
        if "--model" in command:
            event = {"type": "error", "message": "The 'x' model is not supported when using Codex with a ChatGPT account."}
            return subprocess.CompletedProcess(command, 1, stdout=json.dumps(event), stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="fine", stderr="")

    options = {"model": model} if model else {}
    runtime = CodexExecRuntime(codex_command=str(fake_codex), project_root=tmp_path, runner=runner, **options)
    if model:
        with pytest.raises(RuntimeError, match="not supported"):
            runtime.run_text(prompt="p", error_label="w")
    else:
        assert runtime.run_text(prompt="p", error_label="w") == "fine"
    assert len(commands) == commands_run
