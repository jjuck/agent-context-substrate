from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agent_context_substrate.codex_setup import (
    _resolved_codex_plugin_cache_dir,
    codex_config_paths,
    default_codex_local_config,
    detect_codex_cli,
    diagnose_codex,
    doctor_codex,
    resolve_codex_wiki_root,
    read_codex_local_config,
    setup_codex,
    setup_codex_wizard,
    update_codex_local_config,
)
from agent_context_substrate.codex_jobs import CodexJobQueue, default_codex_jobs_path


@pytest.fixture
def no_machine_codex_cli(tmp_path: Path, monkeypatch) -> None:
    """Keep setup/doctor from discovering (and invoking) a Codex CLI installed on this machine."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("PATH", "")


def test_resolved_codex_plugin_cache_dir_uses_registered_manifest_version(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "installed-plugin"
    manifest_path = plugin_dir / ".codex-plugin" / "plugin.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text('{"name":"agent-context-substrate","version":"0.2.0"}\n', encoding="utf-8")
    staged_cache_dir = tmp_path / "cache" / "local"
    staged_cache_dir.mkdir(parents=True)
    registered_cache_dir = staged_cache_dir.parent / "0.2.0"
    registered_cache_dir.mkdir(parents=True)

    assert _resolved_codex_plugin_cache_dir(staged_cache_dir, plugin_dir=plugin_dir) == registered_cache_dir


def test_setup_codex_installs_default_windows_codex_integration(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "Documents" / "LLM Wiki"
    marketplace_root = tmp_path / "marketplace"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)

    result = setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=marketplace_root,
        install_marketplace=True,
        overwrite=True,
    )

    plugin_dir = codex_home / "plugins" / "agent-context-substrate"
    assert result.ok is True
    assert result.status == "installed"
    assert (wiki_root / "_system" / "config.yaml").is_file()
    assert (plugin_dir / "local_config.json").is_file()
    assert not (codex_home / "hooks.json").exists()
    assert json.loads((plugin_dir / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]["Stop"]
    assert (marketplace_root / ".agents" / "plugins" / "marketplace.json").is_file()
    local_config = read_codex_local_config(plugin_dir)
    assert Path(local_config["project_root"]) == project_root
    assert Path(local_config["wiki_root"]) == wiki_root
    assert Path(local_config["codex_home"]) == codex_home
    assert local_config["summary_mode"] == "auto"
    assert local_config["wiki_auto_mode"] == "apply-flexible"
    assert local_config["wiki_write_judge_mode"] == "auto"
    assert local_config["wiki_auto_min_score"] == 0.85
    assert local_config["workspace_scope"] == "all"
    assert local_config["allowed_workspace_roots"] == []
    assert result.doctor_report is not None
    assert result.doctor_report.checks["codex_plugin_installed"] == "ok"
    assert result.doctor_report.checks["codex_user_hook_installed"] == "not-required"
    assert result.doctor_report.checks["hook_primary_installed"] == "ok"
    setup_text = "\n".join([*result.messages, *result.actions])
    assert "Codex app -> Settings -> Hooks" in setup_text
    assert "CLI/TUI fallback" in setup_text or "CLI /hooks is the alternate" in setup_text
    assert "Hook trust is separate from Full Access" in setup_text


def test_setup_codex_default_wiki_root_is_portable_template(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    marketplace_root = tmp_path / "marketplace"
    expected_effective = home / "Documents" / "LLM Wiki"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT", raising=False)
    monkeypatch.delenv("WIKI_PATH", raising=False)
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)

    result = setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=None,
        personal_marketplace_root=marketplace_root,
        install_marketplace=True,
        overwrite=True,
    )

    plugin_dir = codex_home / "plugins" / "agent-context-substrate"
    local_config = read_codex_local_config(plugin_dir)
    assert result.ok is True
    assert (expected_effective / "_system" / "config.yaml").is_file()
    assert local_config["wiki_root"] == "%USERPROFILE%\\Documents\\LLM Wiki"
    assert str(home) not in local_config["wiki_root"]
    assert local_config["wiki_root_source"] == "default-template"
    assert "wiki_root_effective" not in local_config
    assert result.paths["llm_wiki_root"] == expected_effective.resolve(strict=False)
    assert result.paths["wiki_root_effective"] == expected_effective.resolve(strict=False)


def test_setup_codex_explicit_wiki_root_is_recorded_as_explicit(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "custom-wiki"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)

    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )

    local_config = read_codex_local_config(codex_home / "plugins" / "agent-context-substrate")
    assert Path(local_config["wiki_root"]) == wiki_root
    assert local_config["wiki_root_source"] == "explicit"


def test_setup_codex_reinstall_without_wiki_argument_preserves_installed_custom_root(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("PATH", "")
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "custom-wiki"
    marketplace_root = tmp_path / "marketplace"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=marketplace_root,
        overwrite=True,
    )
    update_codex_local_config(
        codex_home / "plugins" / "agent-context-substrate",
        {"trigger_strategy": "hook-primary"},
    )

    result = setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=None,
        personal_marketplace_root=marketplace_root,
        overwrite=True,
    )
    config = read_codex_local_config(codex_home / "plugins" / "agent-context-substrate")

    assert result.paths["wiki_root_effective"] == wiki_root.resolve(strict=False)
    assert config["wiki_root"] == str(wiki_root)
    assert config["wiki_root_source"] == "explicit"
    assert config["trigger_strategy"] == "hook-primary"
    assert "legacy synchronous hook-primary" in "\n".join(result.messages)
    assert "trusted Stop hook only enqueues" not in "\n".join(result.messages)


def test_codex_wiki_root_resolver_preserves_legacy_absolute_config(tmp_path: Path) -> None:
    legacy_root = tmp_path / "legacy-wiki"

    resolved = resolve_codex_wiki_root({"wiki_root": str(legacy_root)}, env={})

    assert resolved.path == legacy_root.resolve(strict=False)
    assert resolved.source == "legacy"


def test_codex_wiki_root_resolver_prefers_env_override(tmp_path: Path) -> None:
    config_root = tmp_path / "config-wiki"
    env_root = tmp_path / "env-wiki"

    resolved = resolve_codex_wiki_root(
        {"wiki_root": str(config_root), "wiki_root_source": "explicit"},
        env={"AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT": str(env_root)},
    )

    assert resolved.path == env_root.resolve(strict=False)
    assert resolved.source == "env:AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT"


def test_default_codex_local_config_does_not_persist_env_wiki_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_CONTEXT_SUBSTRATE_WIKI_ROOT", str(tmp_path / "env-wiki"))

    config = default_codex_local_config(
        codex_home=tmp_path / "codex-home",
        project_root=tmp_path / "project",
        wiki_root=None,
    )

    assert config["wiki_root"] == "%USERPROFILE%\\Documents\\LLM Wiki"
    assert config["wiki_root_source"] == "default-template"
    assert config["workspace_scope"] == "all"
    assert config["allowed_workspace_roots"] == []
    assert config["trigger_strategy"] == "hook-enqueue"
    assert config["worker_lease_seconds"] > config["worker_job_timeout_seconds"]
    assert config["worker_lock_contention_retry_seconds"] == 60
    assert config["canonical_config_path"] == str(
        tmp_path / "codex-home" / "plugins" / "agent-context-substrate" / "local_config.json"
    )





def test_setup_codex_dry_run_does_not_write_paths(tmp_path: Path) -> None:
    result = setup_codex(
        codex_home=tmp_path / "codex-home",
        project_root=tmp_path / "project",
        wiki_root=tmp_path / "wiki",
        dry_run=True,
    )

    assert result.ok is True
    assert result.status == "dry-run"
    assert not (tmp_path / "codex-home").exists()
    assert "init-wiki" in "\n".join(result.actions)
    assert "install-codex-plugin" in "\n".join(result.actions)


def test_doctor_codex_reports_required_and_optional_checks(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)

    assert report.ok is True
    assert report.checks["package_importable"] == "ok"
    assert report.checks["codex_plugin_installed"] == "ok"
    assert report.checks["codex_state_sqlite_exists"] == "warn"
    assert report.checks["watcher_fallback_available"] == "ok"
    doctor_text = "\n".join(report.messages)
    assert "Codex source SQLite" in doctor_text
    assert "Codex app -> Settings -> Hooks" in doctor_text
    assert "CLI /hooks is the alternate" in doctor_text
    assert "Full Access" in doctor_text


def test_doctor_codex_warns_about_recent_workspace_guard_skips(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    local_config_path = codex_home / "plugins" / "agent-context-substrate" / "local_config.json"
    local_config = json.loads(local_config_path.read_text(encoding="utf-8"))
    local_config.update(
        {
            "workspace_scope": "restricted",
            "allowed_workspace_roots": [str(tmp_path / "Documents" / "Codex")],
        }
    )
    local_config_path.write_text(json.dumps(local_config), encoding="utf-8")
    event_log = project_root / "data" / "index" / "codex_hook_events.jsonl"
    event_log.parent.mkdir(parents=True, exist_ok=True)
    event_log.write_text(
        json.dumps(
            {
                "timestamp": "2026-06-21T12:00:00+00:00",
                "status": "skipped",
                "detail": "cwd outside configured project_root",
                "hook_event_name": "Stop",
                "session_id": "thread-1",
                "cwd": str(tmp_path / "Documents" / "Codex" / "ordinary-workspace"),
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)

    assert report.checks["codex_hook_recent_workspace_skips"] == "warn"
    assert "cwd outside configured project_root" in "\n".join(report.messages)
    assert "allowed_workspace_roots" in "\n".join(report.messages)

    with event_log.open("a", encoding="utf-8") as events:
        events.write(json.dumps({"status": "enqueued", "cwd": str(project_root)}) + "\n")
        events.write(json.dumps({"status": "skipped", "detail": "cwd outside configured allowed_workspace_roots",
                                 "cwd": str(tmp_path / "private")}) + "\n")
    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)
    assert report.checks["codex_hook_recent_workspace_skips"] == "ok"


@pytest.mark.usefixtures("no_machine_codex_cli")
def test_diagnose_codex_fix_recreates_safe_missing_codex_files(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)

    report = diagnose_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        fix=True,
    )

    assert report.ok is True
    assert (wiki_root / "_system" / "config.yaml").is_file()
    assert (codex_home / "plugins" / "agent-context-substrate" / "local_config.json").is_file()
    assert not (codex_home / "hooks.json").exists()
    actions = "\n".join(report.actions)
    assert "Codex app -> Settings -> Hooks" in actions
    assert "CLI /hooks" in actions
    assert not any(issue.startswith("codex_user_hook_installed=") for issue in report.issues)
    assert "--dangerously-bypass-hook-trust" not in "\n".join(report.actions)


@pytest.mark.usefixtures("no_machine_codex_cli")
def test_setup_codex_user_hook_requires_explicit_opt_in(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    result = setup_codex(
        codex_home=codex_home,
        project_root=tmp_path / "project",
        wiki_root=tmp_path / "wiki",
        install_marketplace=False,
        install_user_hook=True,
    )

    assert result.ok is True
    assert (codex_home / "hooks.json").is_file()
    plugin_dir = codex_home / "plugins" / "agent-context-substrate"
    assert json.loads((plugin_dir / "hooks" / "hooks.json").read_text(encoding="utf-8")) == {"hooks": {}}
    assert result.doctor_report.checks["codex_user_hook_installed"] == "ok"
    assert result.doctor_report.checks["codex_plugin_registered"] == "not-required"
    assert "--install-user-hook" in "\n".join(result.actions)


@pytest.mark.parametrize("repair", ["setup", "wizard", "diagnose"])
@pytest.mark.usefixtures("no_machine_codex_cli")
def test_setup_entry_points_restore_bundled_hook_and_preserve_other_hooks(tmp_path: Path, repair: str) -> None:
    codex_home = tmp_path / "codex"
    paths = dict(
        codex_home=codex_home,
        project_root=tmp_path / "project",
        wiki_root=tmp_path / "wiki",
        personal_marketplace_root=tmp_path / "marketplace",
    )
    setup_codex(**paths, install_user_hook=True)
    hooks_path = codex_home / "hooks.json"
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    other = {"hooks": [{"type": "command", "command": "echo other"}]}
    hooks["hooks"]["Stop"].append(other)
    hooks["hooks"]["SessionStart"] = [other]
    hooks_path.write_text(json.dumps(hooks), encoding="utf-8")
    plugin_dir = codex_home / "plugins" / "agent-context-substrate"

    if repair == "wizard":
        result = setup_codex_wizard(**paths, assume_yes=True)
    elif repair == "diagnose":
        (plugin_dir / "local_config.json").unlink()
        result = diagnose_codex(**paths, fix=True)
    else:
        result = setup_codex(**paths)

    assert result.ok is True
    assert json.loads(hooks_path.read_text(encoding="utf-8"))["hooks"] == {
        "Stop": [other], "SessionStart": [other],
    }
    assert json.loads((plugin_dir / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]["Stop"]
    assert result.doctor_report.checks["codex_user_hook_installed"] == "not-required"
    assert "settings -> hooks" in "\n".join(result.actions).lower()


@pytest.mark.parametrize("broken_bundle", ["empty", "missing-script"])
def test_doctor_warns_when_neither_user_nor_bundled_hook_is_available(tmp_path: Path, broken_bundle: str) -> None:
    paths = dict(codex_home=tmp_path / "codex", project_root=tmp_path / "project", wiki_root=tmp_path / "wiki")
    setup_codex(**paths, install_marketplace=False)
    hooks_dir = paths["codex_home"] / "plugins" / "agent-context-substrate" / "hooks"
    if broken_bundle == "empty":
        (hooks_dir / "hooks.json").write_text('{"hooks": {}}', encoding="utf-8")
    else:
        (hooks_dir / "codex_stop_finalize.py").unlink()

    report = diagnose_codex(**paths)

    assert "codex_user_hook_installed=warn" in report.issues
    assert any("restore the bundled Stop hook" in action for action in report.actions)


def test_codex_config_paths_and_updates_local_config(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    plugin_dir = codex_home / "plugins" / "agent-context-substrate"

    paths = codex_config_paths(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)
    assert paths["codex_sqlite"] == codex_home / "state_5.sqlite"
    assert paths["llm_wiki_root"] == wiki_root
    assert paths["acs_artifacts"] == project_root / "data"

    updated = update_codex_local_config(plugin_dir, {"hook_timeout_seconds": 42})

    assert updated["hook_timeout_seconds"] == 42
    assert json.loads((plugin_dir / "local_config.json").read_text(encoding="utf-8"))["hook_timeout_seconds"] == 42


def test_detect_codex_cli_prefers_windows_app_candidate_when_path_codex_is_npm_shim(tmp_path: Path) -> None:
    npm_dir = tmp_path / "npm"
    app_dir = tmp_path / "local-app-data" / "OpenAI" / "Codex" / "bin" / "abcd1234"
    npm_dir.mkdir()
    app_dir.mkdir(parents=True)
    path_shim = npm_dir / "codex.ps1"
    app_cli = app_dir / "codex.exe"
    path_shim.write_text("# npm shim\n", encoding="utf-8")
    app_cli.write_text("", encoding="utf-8")

    detection = detect_codex_cli(path_entries=[npm_dir], local_app_data=tmp_path / "local-app-data")

    assert detection.status == "ok"
    assert detection.path_kind == "npm-shim"
    assert detection.path_codex == path_shim
    assert detection.app_cli_path == app_cli
    assert detection.recommended_path == app_cli
    assert detection.versioned_app_cli_candidates == [app_cli]
    assert "npm shim" in "\n".join(detection.messages)


def test_detect_codex_cli_prefers_versioned_app_binary_over_stale_direct_binary(tmp_path: Path) -> None:
    npm_dir = tmp_path / "npm"
    app_bin = tmp_path / "local-app-data" / "OpenAI" / "Codex" / "bin"
    versioned_dir = app_bin / "new-build"
    npm_dir.mkdir()
    versioned_dir.mkdir(parents=True)
    (npm_dir / "codex.cmd").write_text("@echo off\n", encoding="utf-8")
    direct_cli = app_bin / "codex.exe"
    versioned_cli = versioned_dir / "codex.exe"
    direct_cli.write_text("stale", encoding="utf-8")
    versioned_cli.write_text("current", encoding="utf-8")

    detection = detect_codex_cli(path_entries=[npm_dir], local_app_data=tmp_path / "local-app-data")

    assert detection.direct_app_cli_path == direct_cli
    assert detection.versioned_app_cli_candidates == [versioned_cli]
    assert detection.recommended_path == versioned_cli


def test_detect_codex_cli_reports_all_windows_candidates_and_path_order(tmp_path: Path) -> None:
    npm_dir = tmp_path / "AppData" / "Roaming" / "npm"
    standalone_dir = tmp_path / "LocalAppData" / "Programs" / "OpenAI" / "Codex" / "bin"
    direct_app_dir = tmp_path / "LocalAppData" / "OpenAI" / "Codex" / "bin"
    versioned_app_dir = direct_app_dir / "fb2111b91430cb17"
    npm_dir.mkdir(parents=True)
    standalone_dir.mkdir(parents=True)
    versioned_app_dir.mkdir(parents=True)
    path_shim = npm_dir / "codex.ps1"
    standalone_cli = standalone_dir / "codex.exe"
    versioned_cli = versioned_app_dir / "codex.exe"
    path_shim.write_text("# npm shim\n", encoding="utf-8")
    standalone_cli.write_text("", encoding="utf-8")
    versioned_cli.write_text("", encoding="utf-8")

    detection = detect_codex_cli(
        path_entries=[npm_dir, standalone_dir],
        local_app_data=tmp_path / "LocalAppData",
    )

    assert detection.path_kind == "npm-shim"
    assert detection.path_codex_candidates == [path_shim, standalone_cli]
    assert detection.standalone_cli_path == standalone_cli
    assert detection.versioned_app_cli_candidates == [versioned_cli]
    assert detection.recommended_path == standalone_cli
    assert detection.npm_precedes_openai_cli is True
    assert "All PATH codex candidates" in "\n".join(detection.messages)


def test_detect_codex_cli_reports_missing_when_only_npm_shim_exists(tmp_path: Path) -> None:
    npm_dir = tmp_path / "npm"
    npm_dir.mkdir()
    path_shim = npm_dir / "codex.cmd"
    path_shim.write_text("@echo off\n", encoding="utf-8")

    detection = detect_codex_cli(path_entries=[npm_dir], local_app_data=tmp_path / "missing-local-app-data")

    assert detection.status == "warn"
    assert detection.path_kind == "npm-shim"
    assert detection.recommended_path is None
    assert "Codex app CLI candidate was not found" in "\n".join(detection.messages)


def test_setup_codex_pins_detected_direct_codex_cli(tmp_path: Path, monkeypatch) -> None:
    local_app_data = tmp_path / "LocalAppData"
    codex_cli = local_app_data / "OpenAI" / "Codex" / "bin" / "codex.exe"
    codex_cli.parent.mkdir(parents=True)
    codex_cli.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("PATH", "")
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)

    result = setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )

    local_config = read_codex_local_config(codex_home / "plugins" / "agent-context-substrate")
    assert result.ok is True
    assert local_config["codex_cli_command"] == str(codex_cli)
    for key in ["personal_marketplace_plugin_dir", "codex_plugin_cache_dir"]:
        replica = json.loads((result.paths[key] / "local_config.json").read_text(encoding="utf-8"))
        assert replica == local_config
    assert result.doctor_report is not None
    assert result.doctor_report.checks["codex_summary_cli_direct"] == "ok"
    assert "Codex summary CLI pinned" in "\n".join(result.messages)


def test_doctor_codex_reports_async_queue_and_dead_letters(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    queue = CodexJobQueue(default_codex_jobs_path(project_root))
    job = queue.enqueue(
        thread_id="thread-dead",
        rollout_fingerprint='{"mtime_ns":1,"rollout_path":"rollout.jsonl","size":2}',
        config_digest="digest",
    )
    leased = queue.claim(worker_id="test", lease_seconds=30)
    assert leased is not None and leased.id == job.id
    assert queue.dead_letter(leased.id, leased.lease_token, error="boom") is True

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)

    assert report.checks["codex_trigger_strategy"] == "ok"
    assert report.checks["codex_job_queue"] == "ok"
    assert report.checks["codex_worker_heartbeat"] == "warn"
    assert report.checks["codex_dead_letter_queue"] == "warn"


def test_doctor_codex_warns_when_legacy_sync_hook_is_still_configured(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    update_codex_local_config(
        codex_home / "plugins" / "agent-context-substrate",
        {"trigger_strategy": "hook-primary"},
    )

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)
    report_text = "\n".join(report.messages)

    assert report.checks["codex_trigger_strategy"] == "warn"
    assert "legacy synchronous hook-primary" in report_text
    assert "durably enqueues work" not in report_text


def test_setup_codex_registers_personal_plugin_with_detected_codex_cli(tmp_path: Path, monkeypatch) -> None:
    local_app_data = tmp_path / "LocalAppData"
    codex_cli = local_app_data / "OpenAI" / "Codex" / "bin" / "codex.exe"
    codex_cli.parent.mkdir(parents=True)
    codex_cli.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("PATH", "")
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    marketplace_root = tmp_path / "marketplace"
    (project_root / "src" / "agent_context_substrate").mkdir(parents=True)
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append([str(part) for part in command])
        assert kwargs["env"]["CODEX_HOME"] == str(codex_home)
        if command[1:3] == ["plugin", "add"]:
            assert command[3:] == ["agent-context-substrate@personal", "--json"]
            return subprocess.CompletedProcess(args=command, returncode=0, stdout='{"ok":true}\n', stderr="")
        if command[1:3] == ["plugin", "list"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=(
                    "Marketplace `personal`\n"
                    "PLUGIN                            STATUS              VERSION  PATH\n"
                    "agent-context-substrate@personal  installed, enabled  0.2.0   C:\\Users\\USER\\plugins\\agent-context-substrate\n"
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr("agent_context_substrate.codex_setup.subprocess.run", fake_run)

    result = setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=marketplace_root,
        install_marketplace=True,
        overwrite=True,
    )

    assert result.ok is True
    assert [call[1:4] for call in calls].count(["plugin", "add", "agent-context-substrate@personal"]) == 1
    assert any(call[1:3] == ["plugin", "list"] for call in calls)
    assert result.doctor_report is not None
    assert result.doctor_report.checks["codex_plugin_registered"] == "ok"
    assert "Codex plugin registered with Codex" in "\n".join(result.messages)


def test_doctor_codex_flags_personal_plugin_not_installed_in_registry(tmp_path: Path, monkeypatch) -> None:
    local_app_data = tmp_path / "LocalAppData"
    codex_cli = local_app_data / "OpenAI" / "Codex" / "bin" / "codex.exe"
    codex_cli.parent.mkdir(parents=True)
    codex_cli.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    update_codex_local_config(
        codex_home / "plugins" / "agent-context-substrate",
        {"codex_cli_command": str(codex_cli)},
    )

    def fake_run(command, **kwargs):
        assert command[1:3] == ["plugin", "list"]
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout=(
                "Marketplace `personal`\n"
                "PLUGIN                            STATUS         VERSION  PATH\n"
                "agent-context-substrate@personal  not installed           C:\\Users\\USER\\plugins\\agent-context-substrate\n"
            ),
            stderr="",
        )

    monkeypatch.setattr("agent_context_substrate.codex_setup.subprocess.run", fake_run)

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)

    assert report.ok is False
    assert report.checks["codex_plugin_registered"] == "missing"
    assert "codex plugin add agent-context-substrate@personal" in "\n".join(report.messages)


def test_doctor_codex_reports_summary_cli_and_service_tier_default(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    plugin_dir = codex_home / "plugins" / "agent-context-substrate"
    update_codex_local_config(
        plugin_dir,
        {"summary_mode": "auto", "codex_cli_command": str(tmp_path / "missing-codex.exe")},
    )
    (codex_home / "config.toml").write_text('service_tier = "default"\n', encoding="utf-8")

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)

    assert report.checks["codex_summary_cli_config"] == "warn"
    assert report.checks["codex_summary_cli_direct"] == "warn"
    assert report.checks["codex_summary_smoke"] == "skipped"
    assert report.checks["codex_config_service_tier"] == "warn"
    assert "Codex summary CLI kind" in "\n".join(report.messages)
    assert "service_tier=\"default\"" in "\n".join(report.messages)


def test_doctor_codex_classifies_configured_direct_summary_cli(tmp_path: Path, monkeypatch) -> None:
    local_app_data = tmp_path / "LocalAppData"
    codex_cli = local_app_data / "OpenAI" / "Codex" / "bin" / "codex.exe"
    codex_cli.parent.mkdir(parents=True)
    codex_cli.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    update_codex_local_config(
        codex_home / "plugins" / "agent-context-substrate",
        {"summary_mode": "auto", "codex_cli_command": str(codex_cli)},
    )

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)

    assert report.checks["codex_summary_cli_config"] == "ok"
    assert report.checks["codex_summary_cli_direct"] == "ok"
    assert "Codex summary CLI kind: direct-app-cli" in "\n".join(report.messages)


def test_doctor_codex_recovers_stale_versioned_app_cli(tmp_path: Path, monkeypatch) -> None:
    local_app_data = tmp_path / "LocalAppData"
    codex_bin = local_app_data / "OpenAI" / "Codex" / "bin"
    stale_codex = codex_bin / "old-build" / "codex.exe"
    current_codex = codex_bin / "current-build" / "codex.exe"
    current_codex.parent.mkdir(parents=True)
    current_codex.write_text("", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    update_codex_local_config(
        codex_home / "plugins" / "agent-context-substrate",
        {"summary_mode": "auto", "codex_cli_command": str(stale_codex)},
    )

    def fake_run(command, **_kwargs):
        assert command[0] == str(current_codex)
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout="agent-context-substrate@personal  installed, enabled  0.2.0\n",
            stderr="",
        )

    monkeypatch.setattr("agent_context_substrate.codex_setup.subprocess.run", fake_run)

    report = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)

    assert report.checks["codex_plugin_registered"] == "ok"
    assert report.checks["codex_summary_cli_config"] == "warn"
    assert report.checks["codex_summary_cli_direct"] == "ok"
    assert report.paths["codex_configured_cli"] == stale_codex
    assert report.paths["codex_effective_cli"] == current_codex
    assert "Runtime recovered with the current Codex app CLI" in "\n".join(report.messages)


def test_doctor_codex_summary_smoke_is_opt_in(tmp_path: Path, monkeypatch) -> None:
    codex_home = tmp_path / "codex-home"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("", encoding="utf-8")
    setup_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        personal_marketplace_root=tmp_path / "marketplace",
        overwrite=True,
    )
    update_codex_local_config(
        codex_home / "plugins" / "agent-context-substrate",
        {"summary_mode": "auto", "codex_cli_command": str(fake_codex)},
    )

    def fake_run(command, **kwargs):
        assert command[0] == str(fake_codex)
        if command[1:3] == ["plugin", "list"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout="agent-context-substrate@personal  installed, enabled  0.2.0\n",
                stderr="",
            )
        assert command[command.index("--model") + 1] == "gpt-6.2-sol"
        return subprocess.CompletedProcess(args=command, returncode=0, stdout="ACS_CODEX_SUMMARY_SMOKE_OK\n", stderr="")

    monkeypatch.setattr("agent_context_substrate.codex_setup.subprocess.run", fake_run)

    skipped = doctor_codex(codex_home=codex_home, project_root=project_root, wiki_root=wiki_root)
    smoked = doctor_codex(
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        summary_smoke=True,
    )

    assert skipped.checks["codex_summary_smoke"] == "skipped"
    assert smoked.checks["codex_summary_smoke"] == "ok"
