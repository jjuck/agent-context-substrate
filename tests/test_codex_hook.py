from __future__ import annotations

from importlib.resources import files
from pathlib import Path
import json
import os
import subprocess
import sys
import shutil

import pytest

import agent_context_substrate.codex_hook as codex_hook
from agent_context_substrate.codex_hook import (
    CodexHookCommandRunnerResult,
    build_codex_stop_finalize_decision,
    run_codex_stop_finalize_hook,
)
from agent_context_substrate.codex_jobs import CodexJobQueue, default_codex_jobs_path


def _write_plugin_config(plugin_root: Path, *, project_root: Path, wiki_root: Path | str, codex_home: Path) -> None:
    plugin_root.mkdir(parents=True, exist_ok=True)
    (plugin_root / "local_config.json").write_text(
        json.dumps({"project_root": str(project_root), "wiki_root": str(wiki_root),
                    "codex_home": str(codex_home)}),
        encoding="utf-8",
    )


def test_stop_hook_decision_builds_codex_finalize_command_for_project_thread(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=wiki_root, codex_home=codex_home)
    payload = {
        "hook_event_name": "Stop",
        "session_id": "thread-1",
        "cwd": str(project_root / "subdir"),
    }

    decision = build_codex_stop_finalize_decision(
        payload=payload,
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is True
    assert decision.command == [
        "python",
        "-m",
        "agent_context_substrate.cli",
        "codex-finalize",
        "--thread-id",
        "thread-1",
        "--project-root",
        str(project_root),
        "--wiki-root",
        str(wiki_root),
        "--codex-home",
        str(codex_home),
    ]
    assert decision.cwd == project_root


def test_stop_hook_decision_allows_any_workspace_by_default(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "acs-install"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    workspace = tmp_path / "external-drive" / "ordinary-workspace"
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=wiki_root, codex_home=codex_home)

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(workspace),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is True
    assert decision.command[decision.command.index("--project-root") + 1] == str(project_root.resolve(strict=False))
    assert decision.cwd == project_root.resolve(strict=False)


def test_stop_hook_decision_respects_configured_allowed_workspace_roots(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "acs-install"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    workspace_root = tmp_path / "team-workspaces"
    workspace = workspace_root / "feature-a"
    plugin_root.mkdir(parents=True)
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "allowed_workspace_roots": [str(workspace_root)],
            }
        ),
        encoding="utf-8",
    )

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(workspace),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is True
    assert decision.command[decision.command.index("--project-root") + 1] == str(project_root.resolve(strict=False))


def test_stop_hook_prefers_env_wiki_root_over_local_config(tmp_path: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    config_wiki_root = tmp_path / "config-wiki"
    env_wiki_root = tmp_path / "env-wiki"
    codex_home = tmp_path / "codex"
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=config_wiki_root, codex_home=codex_home)
    monkeypatch.setenv("AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT", str(env_wiki_root))

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is True
    assert decision.command[decision.command.index("--wiki-root") + 1] == str(env_wiki_root.resolve(strict=False))


def test_stop_hook_expands_template_wiki_root_from_local_config(tmp_path: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    home = tmp_path / "home"
    codex_home = tmp_path / "codex"
    _write_plugin_config(
        plugin_root,
        project_root=project_root,
        wiki_root="%USERPROFILE%\\Documents\\LLM Wiki",
        codex_home=codex_home,
    )
    monkeypatch.setenv("USERPROFILE", str(home))

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is True
    assert decision.command[decision.command.index("--wiki-root") + 1] == str((home / "Documents" / "LLM Wiki").resolve(strict=False))


def test_stop_hook_skips_when_wiki_root_cannot_be_resolved(tmp_path: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    codex_home = tmp_path / "codex"
    _write_plugin_config(
        plugin_root,
        project_root=project_root,
        wiki_root="%MISSING_ACS_WIKI_ROOT%\\LLM Wiki",
        codex_home=codex_home,
    )
    monkeypatch.delenv("AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT", raising=False)
    monkeypatch.delenv("WIKI_PATH", raising=False)

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is False
    assert decision.skip_reason == "no wiki root resolved"


@pytest.mark.parametrize("cwd", [None, "", ".", "child"])
def test_restricted_stop_requires_absolute_workspace(tmp_path: Path, monkeypatch, cwd) -> None:
    monkeypatch.chdir(tmp_path)
    decision = build_codex_stop_finalize_decision(
        payload={"hook_event_name": "Stop", "session_id": "thread", "cwd": cwd},
        plugin_root=tmp_path,
        config={"project_root": str(tmp_path), "wiki_root": str(tmp_path / "wiki"), "workspace_scope": "restricted"},
    )
    assert not decision.should_finalize
    assert decision.skip_reason == "cwd outside configured allowed_workspace_roots"


@pytest.mark.skipif(os.name != "nt", reason="Windows drive and extended-length path resolution")
@pytest.mark.parametrize("extended_root", [False, True])
def test_restricted_stop_matches_extended_drive_paths_without_expanding_scope(tmp_path, extended_root):
    workspace = tmp_path / "approved"
    workspace.mkdir()
    prefix = "\\\\?\\"
    config = {
        "project_root": str(tmp_path / "legacy"), "wiki_root": str(tmp_path / "wiki"),
        "workspace_scope": "restricted",
        "allowed_workspace_roots": [(prefix if extended_root else "") + str(workspace)],
    }

    def allowed(cwd):
        return build_codex_stop_finalize_decision(
            payload={"hook_event_name": "Stop", "session_id": "thread", "cwd": cwd},
            plugin_root=tmp_path, config=config,
        ).should_finalize

    for base in ("", prefix):
        assert allowed(base + str(workspace))
        assert allowed(base + str(workspace / "sub"))
        assert allowed(base + str(tmp_path / "legacy"))
        assert not allowed(base + str(tmp_path))
        assert not allowed(base + str(tmp_path / "approved-copy"))
        assert not allowed(base + str(workspace / ".." / "different"))
        assert not allowed(base + str(workspace) + ".")
        assert not allowed(base + str(workspace) + ":data")


def test_restricted_stop_anonymizes_both_receipt_and_skip(tmp_path: Path) -> None:
    config = {"project_root": str(tmp_path), "wiki_root": str(tmp_path / "wiki"),
              "workspace_scope": "restricted", "trigger_strategy": "hook-enqueue"}
    (tmp_path / "local_config.json").write_text(json.dumps(config), encoding="utf-8")
    run_codex_stop_finalize_hook(
        plugin_root=tmp_path,
        payload={"hook_event_name": "Stop", "cwd": str(tmp_path.parent / "private-work"),
                 "session_id": "private-session", "turn_id": "private-turn"},
    )
    log = (tmp_path / "data/index/codex_hook_events.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in log.splitlines()]
    assert [event["status"] for event in events] == ["received", "skipped"]
    assert events[0]["trace_id"] == events[1]["trace_id"]
    assert all(event["workspace_excluded"] for event in events)
    assert all(token not in log for token in ("private-work", "private-session", "private-turn"))
    assert not (tmp_path / "data/index/codex_jobs.sqlite3").exists()


def test_stop_hook_decision_skips_cwd_outside_allowed_workspace_roots(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=wiki_root, codex_home=codex_home)
    config_path = plugin_root / "local_config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.update({"workspace_scope": "restricted", "allowed_workspace_roots": [str(project_root)]})
    config_path.write_text(json.dumps(config), encoding="utf-8")

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(tmp_path / "other"),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is False
    assert decision.skip_reason == "cwd outside configured allowed_workspace_roots"


def test_stop_hook_decision_passes_summary_config_to_codex_finalize(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    codex_cli = tmp_path / "Codex" / "bin" / "codex.exe"
    plugin_root.mkdir(parents=True)
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "summary_mode": "auto",
                "summary_cache": True,
                "summary_model": "gpt-5.4",
                "summary_budget": "balanced",
                "codex_cli_command": str(codex_cli),
                "llm_redact": False,
                "llm_max_input_chars": 2048,
                "llm_allow_code_snippets": True,
                "llm_path_policy": "allow",
            }
        ),
        encoding="utf-8",
    )

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is True
    assert "--summary-mode" in decision.command
    assert decision.command[decision.command.index("--summary-mode") + 1] == "auto"
    assert "--summary-cache" in decision.command
    assert decision.command[decision.command.index("--summary-cache") + 1] == "on"
    assert "--summary-model" in decision.command
    assert decision.command[decision.command.index("--summary-model") + 1] == "gpt-5.4"
    assert "--summary-budget" in decision.command
    assert decision.command[decision.command.index("--summary-budget") + 1] == "balanced"
    assert "--codex-cli-command" in decision.command
    assert decision.command[decision.command.index("--codex-cli-command") + 1] == str(codex_cli)
    assert "--llm-redact" in decision.command
    assert decision.command[decision.command.index("--llm-redact") + 1] == "off"
    assert "--llm-max-input-chars" in decision.command
    assert decision.command[decision.command.index("--llm-max-input-chars") + 1] == "2048"
    assert "--llm-allow-code-snippets" in decision.command
    assert decision.command[decision.command.index("--llm-allow-code-snippets") + 1] == "on"
    assert "--llm-path-policy" in decision.command
    assert decision.command[decision.command.index("--llm-path-policy") + 1] == "allow"
    assert "False" not in decision.command
    assert "True" not in decision.command


def test_stop_hook_decision_passes_wiki_auto_config_to_codex_finalize(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    plugin_root.mkdir(parents=True)
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "summary_mode": "auto",
                "wiki_auto_mode": "apply-flexible",
                "wiki_write_judge_mode": "auto",
                "wiki_auto_min_score": 0.87,
            }
        ),
        encoding="utf-8",
    )

    decision = build_codex_stop_finalize_decision(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert decision.should_finalize is True
    assert "--wiki-auto-mode" in decision.command
    assert decision.command[decision.command.index("--wiki-auto-mode") + 1] == "apply-flexible"
    assert "--wiki-write-judge-mode" in decision.command
    assert decision.command[decision.command.index("--wiki-write-judge-mode") + 1] == "auto"
    assert "--wiki-auto-min-score" in decision.command
    assert decision.command[decision.command.index("--wiki-auto-min-score") + 1] == "0.87"


def test_stop_hook_runner_never_blocks_codex_on_finalize_failure(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=wiki_root, codex_home=codex_home)
    calls: list[list[str]] = []

    def runner(command: list[str], *, cwd: Path, timeout_seconds: int) -> CodexHookCommandRunnerResult:
        calls.append(command)
        return CodexHookCommandRunnerResult(returncode=7, stdout="", stderr="boom")

    output = run_codex_stop_finalize_hook(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
        runner=runner,
    )

    assert calls
    assert output["continue"] is True
    assert "systemMessage" in output


def test_stop_hook_enqueue_strategy_durably_queues_and_returns_without_finalizing(tmp_path: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / "rollout-thread-queued.jsonl"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_text('{"payload":{"type":"user_message","message":"hello"}}\n', encoding="utf-8")
    plugin_root.mkdir(parents=True)
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "trigger_strategy": "hook-enqueue",
            }
        ),
        encoding="utf-8",
    )
    launches: list[Path] = []
    launch_observed_events: list[list[str]] = []

    def record_worker_launch(**kwargs) -> None:
        launches.append(kwargs["plugin_root"])
        event_path = project_root / "data" / "index" / "codex_hook_events.jsonl"
        launch_observed_events.append(
            [json.loads(line)["status"] for line in event_path.read_text(encoding="utf-8").splitlines()]
            if event_path.exists()
            else []
        )

    monkeypatch.setattr(codex_hook, "_start_codex_worker", record_worker_launch)
    finalize_calls: list[list[str]] = []

    def runner(command: list[str], **_kwargs) -> CodexHookCommandRunnerResult:
        finalize_calls.append(command)
        return CodexHookCommandRunnerResult(returncode=0)

    output = run_codex_stop_finalize_hook(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-queued",
            "turn_id": "turn-1",
            "cwd": str(tmp_path / "workspace"),
        },
        plugin_root=plugin_root,
        python_executable="python",
        runner=runner,
    )

    queue = CodexJobQueue(default_codex_jobs_path(project_root))
    health = queue.health()
    assert output == {"continue": True}
    assert finalize_calls == []
    assert launches == [plugin_root]
    assert launch_observed_events == [["received", "enqueued"]]
    assert health.pending_count == 1
    queued = queue.claim(worker_id="test", lease_seconds=30)
    assert queued is not None
    assert queued.thread_id == "thread-queued"
    assert queued.payload["turn_id"] == "turn-1"
    assert queued.payload["cwd"] == str(tmp_path / "workspace")


def test_stop_hook_enqueue_strategy_coalesces_rapid_stops_to_latest_rollout(tmp_path: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / "rollout-thread-queued.jsonl"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_text("first\n", encoding="utf-8")
    plugin_root.mkdir(parents=True)
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "trigger_strategy": "hook-enqueue",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(codex_hook, "_start_codex_worker", lambda **_kwargs: None)
    payload = {"hook_event_name": "Stop", "session_id": "thread-queued", "cwd": str(tmp_path)}

    run_codex_stop_finalize_hook(payload={**payload, "turn_id": "turn-1"}, plugin_root=plugin_root)
    rollout_path.write_text("first\nsecond\n", encoding="utf-8")
    run_codex_stop_finalize_hook(payload={**payload, "turn_id": "turn-2"}, plugin_root=plugin_root)

    queue = CodexJobQueue(default_codex_jobs_path(project_root))
    health = queue.health()
    latest = queue.claim(worker_id="test", lease_seconds=30)
    assert health.pending_count == 1
    assert health.superseded_count == 1
    assert latest is not None
    assert latest.payload["turn_id"] == "turn-2"


def test_cached_hook_uses_the_canonical_installed_config(tmp_path: Path, monkeypatch) -> None:
    codex_home = tmp_path / "codex"
    canonical_root = codex_home / "plugins" / "agent-context-substrate"
    cached_root = codex_home / "plugins" / "cache" / "personal" / "agent-context-substrate" / "0.2.0"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    rollout_path = codex_home / "sessions" / "rollout-thread-canonical.jsonl"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_text("latest\n", encoding="utf-8")
    canonical_root.mkdir(parents=True)
    cached_root.mkdir(parents=True)
    canonical_config = {
        "project_root": str(project_root),
        "wiki_root": str(wiki_root),
        "codex_home": str(codex_home),
        "trigger_strategy": "hook-enqueue",
    }
    (canonical_root / "local_config.json").write_text(json.dumps(canonical_config), encoding="utf-8")
    (cached_root / "local_config.json").write_text(
        json.dumps(
            {
                **canonical_config,
                "trigger_strategy": "hook-primary",
                "canonical_config_path": str(canonical_root / "local_config.json"),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(codex_hook, "_start_codex_worker", lambda **_kwargs: None)
    finalize_calls: list[list[str]] = []

    run_codex_stop_finalize_hook(
        payload={"hook_event_name": "Stop", "session_id": "thread-canonical", "cwd": str(tmp_path)},
        plugin_root=cached_root,
        runner=lambda command, **_kwargs: (
            finalize_calls.append(command) or CodexHookCommandRunnerResult(returncode=0)
        ),
    )

    assert finalize_calls == []
    assert CodexJobQueue(default_codex_jobs_path(project_root)).health().pending_count == 1


def test_stop_hook_enqueue_failure_is_non_blocking_and_does_not_fall_back_to_sync(tmp_path: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=wiki_root, codex_home=codex_home)
    config_path = plugin_root / "local_config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["trigger_strategy"] = "hook-enqueue"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(codex_hook, "_enqueue_codex_stop_job", lambda **_kwargs: (_ for _ in ()).throw(OSError("disk full")))
    finalize_calls: list[list[str]] = []

    output = run_codex_stop_finalize_hook(
        payload={"hook_event_name": "Stop", "session_id": "thread-fails", "cwd": str(project_root)},
        plugin_root=plugin_root,
        runner=lambda command, **_kwargs: (
            finalize_calls.append(command) or CodexHookCommandRunnerResult(returncode=0)
        ),
    )

    assert output["continue"] is True
    assert "enqueue hook failed" in output["systemMessage"]
    assert finalize_calls == []


def test_stop_hook_surfaces_corrupt_canonical_config_instead_of_silently_skipping(tmp_path: Path) -> None:
    plugin_root = tmp_path / "cached-plugin"
    canonical_path = tmp_path / "codex" / "plugins" / "agent-context-substrate" / "local_config.json"
    plugin_root.mkdir(parents=True)
    canonical_path.parent.mkdir(parents=True)
    canonical_path.write_text("{broken", encoding="utf-8")
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(tmp_path / "project"),
                "wiki_root": str(tmp_path / "wiki"),
                "codex_home": str(tmp_path / "codex"),
                "canonical_config_path": str(canonical_path),
                "trigger_strategy": "hook-enqueue",
            }
        ),
        encoding="utf-8",
    )

    output = run_codex_stop_finalize_hook(
        payload={"hook_event_name": "Stop", "session_id": "thread-corrupt", "cwd": str(tmp_path)},
        plugin_root=plugin_root,
    )

    assert output["continue"] is True
    assert "missing or invalid local_config.json" in output["systemMessage"]
    assert "Run codex-status and doctor-codex first" in output["systemMessage"]
    assert "only for explicit history recovery/backfill" in output["systemMessage"]


def test_stop_hook_subprocess_protocol_is_utf8(tmp_path: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=wiki_root, codex_home=codex_home)

    def fake_run(command, **kwargs):
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        assert kwargs["env"]["PYTHONUTF8"] == "1"
        assert kwargs["env"]["PYTHONIOENCODING"] == "utf-8"
        return subprocess.CompletedProcess(command, 0, stdout="정리 완료", stderr="")

    monkeypatch.setattr("agent_context_substrate.codex_hook.subprocess.run", fake_run)

    output = run_codex_stop_finalize_hook(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-utf8-output",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
    )

    assert output == {"continue": True}


def test_stop_hook_success_marks_watcher_state_processed(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / "rollout-thread-1.jsonl"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_text('{"payload":{"type":"user_message","message":"hello"}}\n', encoding="utf-8")
    _write_plugin_config(plugin_root, project_root=project_root, wiki_root=wiki_root, codex_home=codex_home)

    def runner(command: list[str], *, cwd: Path, timeout_seconds: int) -> CodexHookCommandRunnerResult:
        return CodexHookCommandRunnerResult(returncode=0, stdout="", stderr="")

    output = run_codex_stop_finalize_hook(
        payload={
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
        runner=runner,
    )

    state_path = project_root / "data" / "index" / "codex_watcher_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert output["continue"] is True
    assert state["thread-1"]["rollout_path"] == str(rollout_path)


def test_stop_hook_success_marks_timestamp_rollout_suffix_as_processed(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    thread_id = "019ec59d-f820-7cc3-989f-37501a096c4d"
    rollout_path = codex_home / "sessions" / "2026" / "06" / "14" / f"rollout-2026-06-14T201500Z-{thread_id}.jsonl"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": thread_id, "cwd": str(project_root)}})
        + '\n{"payload":{"type":"user_message","message":"hello"}}\n', encoding="utf-8",
    )
    plugin_root.mkdir(parents=True)
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "workspace_scope": "restricted",
                "allowed_workspace_roots": [str(project_root)],
            }
        ),
        encoding="utf-8",
    )

    def runner(command: list[str], *, cwd: Path, timeout_seconds: int) -> CodexHookCommandRunnerResult:
        assert "--expected-config-digest" in command and "--runtime-plugin-root" in command
        return CodexHookCommandRunnerResult(returncode=0, stdout="", stderr="")

    output = run_codex_stop_finalize_hook(
        payload={
            "hook_event_name": "Stop",
            "session_id": thread_id,
            "cwd": str(project_root),
        },
        plugin_root=plugin_root,
        python_executable="python",
        runner=runner,
    )

    state_path = project_root / "data" / "index" / "codex_watcher_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert output["continue"] is True
    assert state[thread_id]["rollout_path"] == str(rollout_path)


@pytest.mark.parametrize("strategy", ["hook-primary", "hook-enqueue"])
@pytest.mark.parametrize("source", ["outside", "owner", "missing", "legacy", "relative"])
def test_restricted_stop_cannot_claim_an_unverified_rollout(tmp_path: Path, strategy, source, monkeypatch):
    root = tmp_path / "approved"
    home = tmp_path / "codex"
    config = {
        "project_root": str(root), "wiki_root": str(tmp_path / "wiki"), "codex_home": str(home),
        "workspace_scope": "restricted", "trigger_strategy": strategy,
    }
    (tmp_path / "local_config.json").write_text(json.dumps(config), encoding="utf-8")
    meta = {"id": "unrelated" if source == "owner" else "private-thread", "cwd": str(root)}
    if source == "outside":
        meta["cwd"] = str(tmp_path / "private-other")
    elif source == "relative":
        meta["cwd"] = "."
    elif source == "missing":
        meta.pop("cwd")
    lines = [] if source == "legacy" else [{"type": "session_meta", "payload": meta}]
    lines.append({"payload": {"type": "user_message", "message": "never save this"}})
    rollout = home / "sessions" / "rollout-private-thread.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("".join(json.dumps(row) + "\n" for row in lines), encoding="utf-8")
    monkeypatch.setattr(codex_hook, "_start_codex_worker", lambda **kw: pytest.fail("unverified enqueue"))
    result = run_codex_stop_finalize_hook(
        plugin_root=tmp_path, runner=lambda *a, **kw: pytest.fail("unverified finalize"),
        payload={"hook_event_name": "Stop", "cwd": str(root), "session_id": "private-thread", "turn_id": "turn-x"},
    )
    assert result == {"continue": True}
    log = (root / "data/index/codex_hook_events.jsonl").read_text(encoding="utf-8")
    events = [json.loads(row) for row in log.splitlines()]
    assert [e["status"] for e in events] == ["received", "skipped"]
    assert all(e["workspace_excluded"] for e in events)
    assert all(s not in log for s in ("private-thread", "private-other", "turn-x", "never save this"))
    assert not default_codex_jobs_path(root).exists()


def test_restricted_missing_thread_records_anonymous_failure_not_workspace_skip(tmp_path):
    config = {"project_root": str(tmp_path), "wiki_root": str(tmp_path / "wiki"),
              "codex_home": str(tmp_path / "codex"), "workspace_scope": "restricted"}
    (tmp_path / "local_config.json").write_text(json.dumps(config), encoding="utf-8")
    output = run_codex_stop_finalize_hook(
        plugin_root=tmp_path,
        payload={"hook_event_name": "Stop", "cwd": str(tmp_path), "session_id": "missing-secret", "turn_id": "turn-x"},
    )
    assert output["continue"] and "systemMessage" in output
    log = (tmp_path / "data/index/codex_hook_events.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in log.splitlines()]
    assert [row["status"] for row in events] == ["received", "failed"]
    assert events[-1]["failure_reason"] == "thread_not_found"
    assert not any(s in log + str(output) for s in ("missing-secret", "turn-x"))


def test_packaged_stop_hook_script_accepts_utf8_stdin_on_windows_paths(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project-\uac00"
    wiki_root = tmp_path / "wiki-\ub098"
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / "rollout-thread-utf8.jsonl"
    rollout_path.parent.mkdir(parents=True)
    project_root.mkdir()
    wiki_root.mkdir()
    plugin_root.mkdir()
    rollout_path.write_text('{"payload":{"type":"user_message","message":"hello"}}\n', encoding="utf-8")
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "python_executable": sys.executable,
                "python_path_entries": [str(Path(__file__).resolve().parents[1] / "src")],
                "hook_timeout_seconds": 60,
                "summary_mode": "auto",
                "summary_cache": True,
                "codex_cli_command": str(tmp_path / "missing-codex.exe"),
                "llm_redact": False,
                "llm_allow_code_snippets": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    script_path = (
        files("agent_context_substrate")
        / "assets"
        / "codex_plugin"
        / "agent-context-substrate"
        / "hooks"
        / "codex_stop_finalize.py"
    )
    payload = json.dumps(
        {
            "hook_event_name": "Stop",
            "session_id": "thread-utf8",
            "cwd": str(project_root),
            "last_assistant_message": "\uc815\ub9ac \uc644\ub8cc",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    env = {
        **{key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        "PLUGIN_ROOT": str(plugin_root),
    }

    completed = subprocess.run(
        [sys.executable, str(script_path)],
        input=payload,
        capture_output=True,
        env=env,
        timeout=120,
        check=False,
    )

    state = json.loads((project_root / "data" / "index" / "codex_watcher_state.json").read_text(encoding="utf-8"))
    events = [
        json.loads(line)
        for line in (project_root / "data" / "index" / "codex_hook_events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert completed.returncode == 0
    assert json.loads(completed.stdout.decode("utf-8")) == {"continue": True}
    assert state["thread-utf8"]["rollout_path"] == str(rollout_path)
    assert events[-1]["status"] == "finalized"
    assert events[-1]["session_id"] == "thread-utf8"
    assert events[-1]["plugin_root"] == str(plugin_root)
    assert Path(events[-1]["script_path"]).name == "codex_stop_finalize.py"
    summary_path = project_root / "data" / "exports" / "summaries" / "thread-utf8-micro-v2.json"
    summary_payload = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary_payload["metadata"]["fallback_from"] == "auto"
    assert summary_payload["metadata"]["fallback_reason"] == "codex_cli_unavailable"


def test_packaged_stop_hook_script_allows_default_codex_workspace_outside_artifact_root(
    tmp_path: Path,
    monkeypatch,
) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "acs-install"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    home = tmp_path / "home"
    workspace = home / "Documents" / "Codex" / "2026-06-21" / "ordinary-workspace"
    rollout_path = codex_home / "sessions" / "rollout-thread-workspace.jsonl"
    rollout_path.parent.mkdir(parents=True)
    project_root.mkdir()
    wiki_root.mkdir()
    plugin_root.mkdir()
    workspace.mkdir(parents=True)
    rollout_path.write_text('{"payload":{"type":"user_message","message":"hello from workspace"}}\n', encoding="utf-8")
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "python_executable": sys.executable,
                "python_path_entries": [str(Path(__file__).resolve().parents[1] / "src")],
                "hook_timeout_seconds": 60,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    script_path = (
        files("agent_context_substrate")
        / "assets"
        / "codex_plugin"
        / "agent-context-substrate"
        / "hooks"
        / "codex_stop_finalize.py"
    )
    payload = json.dumps(
        {
            "hook_event_name": "Stop",
            "session_id": "thread-workspace",
            "cwd": str(workspace),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    env = {
        **{key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        "PLUGIN_ROOT": str(plugin_root),
        "USERPROFILE": str(home),
        "HOME": str(home),
    }
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))

    completed = subprocess.run(
        [sys.executable, str(script_path)],
        input=payload,
        capture_output=True,
        env=env,
        timeout=120,
        check=False,
    )

    state = json.loads((project_root / "data" / "index" / "codex_watcher_state.json").read_text(encoding="utf-8"))
    events = [
        json.loads(line)
        for line in (project_root / "data" / "index" / "codex_hook_events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert completed.returncode == 0
    assert json.loads(completed.stdout.decode("utf-8")) == {"continue": True}
    assert state["thread-workspace"]["rollout_path"] == str(rollout_path)
    assert events[-1]["status"] == "finalized"
    assert events[-1]["cwd"] == str(workspace)


def test_packaged_stop_hook_script_marks_timestamp_rollout_suffix_processed(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home = tmp_path / "codex"
    thread_id = "019ec59d-f820-7cc3-989f-37501a096c4d"
    rollout_path = codex_home / "sessions" / "2026" / "06" / "14" / f"rollout-2026-06-14T201500Z-{thread_id}.jsonl"
    rollout_path.parent.mkdir(parents=True)
    project_root.mkdir()
    wiki_root.mkdir()
    plugin_root.mkdir()
    rollout_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-06-14T20:15:00Z",
                        "payload": {"type": "user_message", "message": "hello from latest Codex"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-06-14T20:16:00Z",
                        "payload": {"type": "agent_message", "message": "done"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (plugin_root / "local_config.json").write_text(
        json.dumps(
            {
                "project_root": str(project_root),
                "wiki_root": str(wiki_root),
                "codex_home": str(codex_home),
                "python_executable": sys.executable,
                "python_path_entries": [str(Path(__file__).resolve().parents[1] / "src")],
                "hook_timeout_seconds": 60,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    script_path = (
        files("agent_context_substrate")
        / "assets"
        / "codex_plugin"
        / "agent-context-substrate"
        / "hooks"
        / "codex_stop_finalize.py"
    )
    payload = json.dumps(
        {
            "hook_event_name": "Stop",
            "session_id": thread_id,
            "cwd": str(project_root),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    env = {
        **{key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        "PLUGIN_ROOT": str(plugin_root),
    }

    completed = subprocess.run(
        [sys.executable, str(script_path)],
        input=payload,
        capture_output=True,
        env=env,
        timeout=120,
        check=False,
    )

    state = json.loads((project_root / "data" / "index" / "codex_watcher_state.json").read_text(encoding="utf-8"))
    assert completed.returncode == 0
    assert json.loads(completed.stdout.decode("utf-8")) == {"continue": True}
    assert state[thread_id]["rollout_path"] == str(rollout_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows commandWindows launcher regression")
@pytest.mark.parametrize("shell", ["powershell.exe", "cmd.exe"])
def test_packaged_windows_command_launches_from_unrelated_cwd(tmp_path: Path, shell: str) -> None:
    """Exercise the shipped command, including shell parsing and plugin-root lookup."""
    asset = files("agent_context_substrate") / "assets/codex_plugin/agent-context-substrate"
    plugin_root = tmp_path / "plugin 한글 & apostrophe's $root %value%"
    (plugin_root / "hooks").mkdir(parents=True)
    shutil.copyfile(asset / "hooks/codex_stop_finalize.py", plugin_root / "hooks/codex_stop_finalize.py")
    project_root = tmp_path / "project"
    project_root.mkdir()
    cwd = tmp_path / "unrelated"
    cwd.mkdir()
    (plugin_root / "local_config.json").write_text(json.dumps({
        "project_root": str(project_root), "wiki_root": str(tmp_path / "wiki"),
        "workspace_scope": "restricted",
    }), encoding="utf-8")
    command = json.loads((asset / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0]["commandWindows"]
    env = {**os.environ, "PLUGIN_ROOT": str(plugin_root),
           "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")}
    if shell == "cmd.exe":
        # cmd /s /c needs an intact command line; list2cmdline would escape its inner quotes.
        argv = subprocess.list2cmdline([shutil.which(shell), "/d", "/s", "/c"]) + ' "' + command + '"'
    else:
        argv = [shell, "-NoProfile", "-NonInteractive", "-Command", command]
    completed = subprocess.run(argv, input=json.dumps({
        "hook_event_name": "Stop", "session_id": "launcher-check", "cwd": str(cwd)
    }).encode(), cwd=cwd, env=env, capture_output=True, timeout=20, check=False)
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    assert json.loads(completed.stdout) == {"continue": True}
    event = json.loads((project_root / "data/index/codex_hook_events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert event["status"] == "skipped"
    assert event["detail"] == "cwd outside configured allowed_workspace_roots"
    assert event["plugin_root"] == str(plugin_root)


def test_packaged_hook_failure_is_ascii_json_with_utf8_child_output(tmp_path: Path) -> None:
    asset = files("agent_context_substrate") / "assets/codex_plugin/agent-context-substrate"
    plugin_root = tmp_path / "plugin"
    project_root = tmp_path / "project"
    project_root.mkdir()
    plugin_root.mkdir()
    # A failing CLI fixture proves stderr survives Windows code pages and produces valid JSON.
    module = tmp_path / "module/agent_context_substrate"
    module.mkdir(parents=True)
    # Shadow only cli.py; every other submodule (codex_hook, ...) still resolves to the real package.
    real_package = Path(sys.modules["agent_context_substrate"].__file__).resolve().parent
    (module / "__init__.py").write_text(f"__path__.append({str(real_package)!r})\n", encoding="utf-8")
    (module / "cli.py").write_text("import sys\nprint('실패: 경로 확인', file=sys.stderr)\nsys.exit(7)\n", encoding="utf-8")
    (plugin_root / "local_config.json").write_text(json.dumps({
        "project_root": str(project_root), "wiki_root": str(tmp_path / "wiki"),
        "python_executable": sys.executable, "python_path_entries": [str(module.parent)]
    }), encoding="utf-8")
    completed = subprocess.run([sys.executable, str(asset / "hooks/codex_stop_finalize.py")],
        input=json.dumps({"hook_event_name": "Stop", "session_id": "failure-check", "cwd": str(project_root)}).encode(),
        env={**os.environ, "PLUGIN_ROOT": str(plugin_root), "PYTHONIOENCODING": "ascii"},
        capture_output=True, timeout=20, check=False)
    assert completed.returncode == 0
    output = json.loads(completed.stdout.decode("ascii"))
    assert output["continue"] is True
    assert "실패: 경로 확인" in output["systemMessage"]
    event = json.loads((project_root / "data/index/codex_hook_events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert event["status"] == "failed"
    assert "실패: 경로 확인" in event["detail"]
