from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
import json
import os
import sqlite3
import subprocess
import shutil
import sys
import tomllib

from .llm_runtime import DEFAULT_LLM_MAX_INPUT_CHARS
from .codex_cli import (
    classify_codex_cli_path,
    default_local_app_data,
    default_windows_apps_dir,
    detect_codex_cli,
    resolve_codex_command,
)
from .codex_exec import CodexExecRuntime
from .codex_hook import _workspace_is_allowed
from .codex_jobs import default_codex_jobs_path
from .codex_source import (
    codex_hook_support_status,
    codex_installed_hook_status,
    resolve_codex_home,
)
from .codex_wiki_root import (
    DEFAULT_CODEX_WIKI_ROOT_TEMPLATE,
    CodexWikiRootResolution,
    resolve_codex_wiki_root,
)
from .codex_worker import default_codex_worker_status_path, read_codex_worker_status
from .distribution import init_wiki, install_codex_plugin
from .paths import HarnessPaths
from .health import hook_summary, hook_summary_line, read_job_counts


CODEX_PLUGIN_NAME = "agent-context-substrate"
CODEX_PERSONAL_PLUGIN_ID = f"{CODEX_PLUGIN_NAME}@personal"
STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_MISSING = "missing"
STATUS_SKIPPED = "skipped"
REQUIRED_CODEX_CHECKS = {
    "python_version",
    "package_importable",
    "project_root_exists",
    "wiki_root_exists",
    "wiki_config_exists",
    "codex_home_exists",
    "codex_plugin_installed",
    "codex_local_config_exists",
    "hook_primary_installed",
    "data_dir_writable",
}


@dataclass(frozen=True)
class CodexPluginRegistryCheck:
    status: str
    messages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CodexHookWorkspaceSkipCheck:
    status: str
    messages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CodexDoctorReport:
    ok: bool
    checks: dict[str, str]
    messages: list[str] = field(default_factory=list)
    paths: dict[str, Path] = field(default_factory=dict)
    stop_trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": dict(self.checks),
            "stop_trace": dict(self.stop_trace),
            "messages": list(self.messages),
            "paths": {name: str(path) for name, path in self.paths.items()},
        }


@dataclass(frozen=True)
class CodexSetupResult:
    ok: bool
    status: str
    paths: dict[str, Path] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    doctor_report: CodexDoctorReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "paths": {name: str(path) for name, path in self.paths.items()},
            "messages": list(self.messages),
            "actions": list(self.actions),
            "doctor_report": self.doctor_report.to_dict() if self.doctor_report is not None else None,
        }


@dataclass(frozen=True)
class CodexDiagnosticReport:
    ok: bool
    issues: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    doctor_report: CodexDoctorReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "issues": list(self.issues),
            "actions": list(self.actions),
            "doctor_report": self.doctor_report.to_dict() if self.doctor_report is not None else None,
        }


def default_windows_wiki_root() -> Path:
    return Path.home() / "Documents" / "LLM Wiki"


def _resolve_user_path(path: Path | str) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def _wiki_root_resolution_for_argument(
    wiki_root: Path | str | None,
    *,
    config: dict[str, Any] | None = None,
) -> CodexWikiRootResolution:
    if wiki_root is not None:
        return resolve_codex_wiki_root({"wiki_root": str(wiki_root), "wiki_root_source": "explicit"})
    return resolve_codex_wiki_root(config or {})


def _wiki_root_config_fields(wiki_root: Path | str | None) -> tuple[str, str]:
    if wiki_root is not None:
        return str(wiki_root), "explicit"
    return DEFAULT_CODEX_WIKI_ROOT_TEMPLATE, "default-template"


def _require_resolved_wiki_root(resolution: CodexWikiRootResolution) -> Path:
    if resolution.path is None:
        raise ValueError(f"Unable to resolve wiki_root from {resolution.raw_value!r}")
    return resolution.path


def _paths_with_wiki_root_resolution(
    paths: dict[str, Any],
    resolution: CodexWikiRootResolution,
) -> dict[str, Any]:
    updated = dict(paths)
    updated["wiki_root"] = resolution.raw_value
    updated["wiki_root_source"] = resolution.source
    updated["wiki_root_effective"] = resolution.path
    updated["llm_wiki_root"] = resolution.path
    return updated


def codex_plugin_dir(codex_home: Path | str | None = None) -> Path:
    return resolve_codex_home(codex_home) / "plugins" / CODEX_PLUGIN_NAME


def codex_config_paths(
    *,
    codex_home: Path | str | None,
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    codex_home_path = resolve_codex_home(codex_home)
    project_root_path = _resolve_user_path(project_root)
    wiki_root_resolution = _wiki_root_resolution_for_argument(wiki_root, config=config)
    wiki_root_path = _require_resolved_wiki_root(wiki_root_resolution)
    return {
        "codex_home": codex_home_path,
        "codex_sqlite": codex_home_path / "state_5.sqlite",
        "codex_rollouts": codex_home_path / "sessions",
        "wiki_root": wiki_root_resolution.raw_value,
        "wiki_root_source": wiki_root_resolution.source,
        "wiki_root_effective": wiki_root_path,
        "llm_wiki_root": wiki_root_path,
        "acs_project_root": project_root_path,
        "acs_artifacts": project_root_path / "data",
        "codex_plugin": codex_home_path / "plugins" / CODEX_PLUGIN_NAME,
        "codex_user_hook": codex_home_path / "hooks.json",
    }


def setup_codex(
    *,
    codex_home: Path | str | None = None,
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    personal_marketplace_root: Path | str | None = None,
    install_user_hook: bool = False,
    install_marketplace: bool = True,
    overwrite: bool = True,
    dry_run: bool = False,
) -> CodexSetupResult:
    codex_home_path = resolve_codex_home(codex_home)
    project_root_path = _resolve_user_path(project_root)
    installed_config = _read_json_object(codex_plugin_dir(codex_home_path) / "local_config.json")
    if wiki_root is None and installed_config:
        wiki_root_resolution = resolve_codex_wiki_root(installed_config, env={})
    else:
        wiki_root_resolution = _wiki_root_resolution_for_argument(wiki_root)
    wiki_root_path = _require_resolved_wiki_root(wiki_root_resolution)
    marketplace_root = _resolve_user_path(personal_marketplace_root) if personal_marketplace_root is not None else Path.home()
    paths = _paths_with_wiki_root_resolution(
        codex_config_paths(codex_home=codex_home_path, project_root=project_root_path, wiki_root=wiki_root_path),
        wiki_root_resolution,
    )
    actions = [
        f"init-wiki --wiki-root {wiki_root_path}",
        (
            "install-codex-plugin "
            f"--codex-home {codex_home_path} --project-root {project_root_path} --wiki-root {wiki_root_path}"
            + (" --install-user-hook" if install_user_hook else "")
        ),
        f"codex-status --codex-home {codex_home_path}",
        f"doctor-codex --codex-home {codex_home_path} --project-root {project_root_path} --wiki-root {wiki_root_path}",
        f"codex plugin add {CODEX_PERSONAL_PLUGIN_ID}",
        "Open Codex app -> Settings -> Hooks, then review/trust the agent-context-substrate Stop hook.",
    ]
    if install_user_hook:
        actions.append("install-codex-plugin --install-user-hook fallback was explicitly requested")
    if dry_run:
        return CodexSetupResult(
            ok=True,
            status="dry-run",
            paths=paths,
            messages=[
                "dry run only; no files were written",
                "non-managed hook trust is not bypassed",
            ],
            actions=actions,
        )

    HarnessPaths(project_root=project_root_path).ensure_project_dirs()
    init_result = init_wiki(wiki_root_path)
    wiki_root_config_value = wiki_root_resolution.raw_value
    wiki_root_config_source = wiki_root_resolution.source
    install_result = install_codex_plugin(
        codex_home=codex_home_path,
        project_root=project_root_path,
        wiki_root=wiki_root_path,
        wiki_root_config_value=wiki_root_config_value,
        wiki_root_source=wiki_root_config_source,
        personal_marketplace_root=marketplace_root if install_marketplace else None,
        install_user_hook=install_user_hook,
        overwrite=overwrite,
    )
    codex_cli = detect_codex_cli()
    if codex_cli.recommended_path is not None:
        effective_config = update_codex_local_config(
            install_result.paths["plugin_dir"],
            {"codex_cli_command": str(codex_cli.recommended_path)},
        )
        _synchronize_codex_config_replicas(install_result.paths, effective_config)
    registry_messages = _register_codex_personal_plugin(
        codex_cli=codex_cli.recommended_path,
        project_root=project_root_path,
        codex_home=codex_home_path,
        enabled=install_marketplace,
    )
    installed_paths = dict(install_result.paths)
    staged_cache_dir = installed_paths.get("codex_plugin_cache_dir")
    if staged_cache_dir is not None:
        installed_paths["codex_plugin_cache_dir"] = _resolved_codex_plugin_cache_dir(
            staged_cache_dir,
            plugin_dir=install_result.paths["plugin_dir"],
        )
    doctor_report = doctor_codex(codex_home=codex_home_path, project_root=project_root_path, wiki_root=wiki_root_path)
    installed_trigger_strategy = str(
        read_codex_local_config(install_result.paths["plugin_dir"]).get("trigger_strategy") or "hook-primary"
    ).strip().lower()
    return CodexSetupResult(
        ok=doctor_report.ok,
        status=install_result.status,
        paths={**paths, **installed_paths, **init_result.paths},
        messages=[
            *init_result.messages,
            *install_result.messages,
            "Codex source SQLite: %USERPROFILE%\\.codex\\state_5.sqlite",
            "Codex rollout JSONL: %USERPROFILE%\\.codex\\sessions\\...\\rollout-*.jsonl",
            f"LLM Wiki default template: {DEFAULT_CODEX_WIKI_ROOT_TEMPLATE}",
            f"LLM Wiki effective root: {wiki_root_path}",
            "ACS artifacts: <PROJECT_ROOT>\\data\\...",
            (
                f"Codex summary CLI pinned: {codex_cli.recommended_path}"
                if codex_cli.recommended_path is not None
                else "Codex summary CLI was not pinned; doctor-codex will report CLI candidates when available."
            ),
            *registry_messages,
            "Hook trust: primary path is Codex app -> Settings -> Hooks -> agent-context-substrate Stop hook -> Trust.",
            "CLI/TUI fallback: run codex, enter /hooks, and trust the same Stop hook.",
            "Hook trust is separate from Full Access, approval mode, and sandbox settings.",
            _setup_trigger_strategy_message(installed_trigger_strategy),
            "Default Windows setup installs the plugin Stop hook only; user hooks.json fallback is opt-in to avoid duplicate Stop hooks.",
        ],
        actions=actions,
        doctor_report=doctor_report,
    )


def setup_codex_wizard(
    *,
    codex_home: Path | str | None = None,
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    personal_marketplace_root: Path | str | None = None,
    assume_yes: bool = False,
) -> CodexSetupResult:
    codex_home_path = resolve_codex_home(codex_home)
    project_root_path = _resolve_user_path(project_root)
    wiki_root_resolution = _wiki_root_resolution_for_argument(wiki_root)
    wiki_root_path = _require_resolved_wiki_root(wiki_root_resolution)
    if not assume_yes:
        print("Agent Context Substrate will use these paths:")
        paths = _paths_with_wiki_root_resolution(
            codex_config_paths(codex_home=codex_home_path, project_root=project_root_path, wiki_root=wiki_root_path),
            wiki_root_resolution,
        )
        for name, path in paths.items():
            print(f"{name}={path}")
        answer = input("Continue with setup? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            return CodexSetupResult(
                ok=False,
                status="cancelled",
                paths=_paths_with_wiki_root_resolution(
                    codex_config_paths(codex_home=codex_home_path, project_root=project_root_path, wiki_root=wiki_root_path),
                    wiki_root_resolution,
                ),
                messages=["setup cancelled by user"],
            )
    return setup_codex(
        codex_home=codex_home_path,
        project_root=project_root_path,
        wiki_root=wiki_root,
        personal_marketplace_root=personal_marketplace_root,
        install_user_hook=False,
        install_marketplace=True,
        overwrite=True,
    )


def doctor_codex(
    *,
    codex_home: Path | str | None = None,
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    summary_smoke: bool = False,
) -> CodexDoctorReport:
    codex_home_path = resolve_codex_home(codex_home)
    project_root_path = _resolve_user_path(project_root)
    plugin_dir = codex_plugin_dir(codex_home_path)
    local_config_path = plugin_dir / "local_config.json"
    local_config = _read_json_object(local_config_path)
    wiki_root_resolution = _wiki_root_resolution_for_argument(wiki_root, config=local_config)
    wiki_root_path = _require_resolved_wiki_root(wiki_root_resolution)
    paths = _paths_with_wiki_root_resolution(
        codex_config_paths(codex_home=codex_home_path, project_root=project_root_path, wiki_root=wiki_root_path),
        wiki_root_resolution,
    )
    plugin_dir = paths["codex_plugin"]
    checks: dict[str, str] = {}

    checks["python_version"] = STATUS_OK if sys.version_info >= (3, 11) else STATUS_MISSING
    checks["package_importable"] = STATUS_OK
    checks["project_root_exists"] = _exists_status(project_root_path)
    checks["project_src_exists"] = _exists_status(project_root_path / "src" / "agent_context_substrate", warn_if_missing=True)
    checks["codex_home_exists"] = _exists_status(codex_home_path)
    checks["codex_state_sqlite_exists"] = _exists_status(paths["codex_sqlite"], warn_if_missing=True)
    checks["codex_rollout_jsonl_exists"] = STATUS_OK if any(
        path.is_file() and path.name.endswith((".jsonl", ".jsonl.zst"))
        for path in paths["codex_rollouts"].rglob("rollout-*.jsonl*")
    ) else STATUS_WARN
    checks["wiki_root_exists"] = _exists_status(wiki_root_path)
    checks["wiki_config_exists"] = _exists_status(wiki_root_path / "_system" / "config.yaml")
    checks["codex_plugin_installed"] = _exists_status(plugin_dir / "skills" / "agent-context-substrate" / "SKILL.md")
    checks["codex_local_config_exists"] = _local_config_status(
        local_config_path=local_config_path,
        project_root=project_root_path,
        wiki_root=wiki_root_path,
        codex_home=codex_home_path,
    )
    bundled_hook_installed = (
        (plugin_dir / "hooks" / "codex_stop_finalize.py").is_file()
        and _hooks_json_has_acs_stop_hook(plugin_dir / "hooks" / "hooks.json", bundled=True)
    )
    checks["codex_user_hook_installed"] = (
        STATUS_OK if _hooks_json_has_acs_stop_hook(codex_home_path / "hooks.json")
        else "not-required" if bundled_hook_installed else STATUS_WARN
    )
    checks["hook_support"] = STATUS_OK if codex_hook_support_status(codex_home=codex_home_path) == "supported" else STATUS_WARN
    checks["hook_primary_installed"] = (
        STATUS_OK if codex_installed_hook_status(codex_home=codex_home_path) == "installed" else STATUS_MISSING
    )
    checks["watcher_fallback_available"] = STATUS_OK
    trigger_strategy = str(local_config.get("trigger_strategy") or "hook-primary").strip().lower()
    checks["codex_trigger_strategy"] = STATUS_OK if trigger_strategy == "hook-enqueue" else STATUS_WARN
    queue_path = default_codex_jobs_path(project_root_path)
    worker_status_path = default_codex_worker_status_path(project_root_path)
    if trigger_strategy == "hook-enqueue":
        if queue_path.exists():
            try:
                queue_counts = read_job_counts(queue_path)
            except (OSError, sqlite3.Error):
                checks["codex_job_queue"] = STATUS_WARN
                checks["codex_dead_letter_queue"] = STATUS_SKIPPED
            else:
                checks["codex_job_queue"] = STATUS_OK
                checks["codex_dead_letter_queue"] = (
                    STATUS_WARN if queue_counts.get("dead_letter") else STATUS_OK
                )
        else:
            checks["codex_job_queue"] = STATUS_WARN
            checks["codex_dead_letter_queue"] = STATUS_SKIPPED
        checks["codex_worker_heartbeat"] = _worker_heartbeat_status(
            read_codex_worker_status(project_root_path),
            lease_seconds=local_config.get("worker_lease_seconds"),
        )
    else:
        checks["codex_job_queue"] = STATUS_SKIPPED
        checks["codex_dead_letter_queue"] = STATUS_SKIPPED
        checks["codex_worker_heartbeat"] = STATUS_SKIPPED
    checks["data_dir_writable"] = _data_dir_writable_status(project_root_path)
    checks["git_available"] = STATUS_OK if shutil.which("git") else STATUS_WARN
    summary_mode = str(local_config.get("summary_mode") or "").strip().lower()
    codex_cli = detect_codex_cli()
    checks["codex_cli_available"] = codex_cli.status
    configured_codex_cli = str(local_config.get("codex_cli_command") or "").strip()
    detected_codex_cli = str(codex_cli.recommended_path) if codex_cli.recommended_path is not None else ""
    effective_codex_cli = resolve_codex_command(configured_codex_cli or None) or ""
    selected_codex_cli = effective_codex_cli or configured_codex_cli
    selected_codex_cli_kind = _selected_codex_cli_kind(selected_codex_cli)
    if checks["codex_user_hook_installed"] == STATUS_OK and not bundled_hook_installed:
        # Direct user hooks do not depend on the marketplace registry.
        plugin_registry = CodexPluginRegistryCheck(status="not-required")
    else:
        plugin_registry = _inspect_codex_plugin_registry(
            selected_codex_cli=effective_codex_cli or detected_codex_cli,
            codex_home=codex_home_path,
        )
    checks["codex_plugin_registered"] = plugin_registry.status
    workspace_skips = _inspect_recent_workspace_guard_skips(
        project_root=project_root_path,
        local_config=local_config,
    )
    checks["codex_hook_recent_workspace_skips"] = workspace_skips.status
    trace = hook_summary(project_root_path, "codex", local_config.get("hook_event_log_path"))
    checks["codex_stop_trace"] = STATUS_WARN if trace["warning_count"] else STATUS_OK
    checks["codex_summary_cli_config"] = _summary_cli_config_status(
        summary_mode=summary_mode,
        configured_codex_cli=configured_codex_cli,
        effective_codex_cli=effective_codex_cli,
    )
    checks["codex_summary_cli_direct"] = _summary_cli_direct_status(
        summary_mode=summary_mode,
        selected_codex_cli_kind=selected_codex_cli_kind,
    )
    checks["codex_summary_smoke"] = _codex_summary_smoke_status(
        summary_mode=summary_mode,
        selected_codex_cli=effective_codex_cli,
        project_root=project_root_path,
        enabled=summary_smoke,
    )
    checks["codex_config_service_tier"] = _codex_service_tier_status(codex_home_path / "config.toml")
    checks["obsidian_available"] = STATUS_OK if shutil.which("obsidian") or shutil.which("Obsidian") else STATUS_WARN

    ok = all(checks.get(name) == STATUS_OK for name in REQUIRED_CODEX_CHECKS)
    if checks.get("codex_plugin_registered") == STATUS_MISSING or trace["warning_count"]:
        ok = False
    report_paths = dict(paths)
    report_paths["wiki_root_effective"] = wiki_root_path
    report_paths["codex_job_queue"] = queue_path
    report_paths["codex_worker_status"] = worker_status_path
    if codex_cli.path_codex is not None:
        report_paths["codex_path_cli"] = codex_cli.path_codex
    if codex_cli.app_cli_path is not None:
        report_paths["codex_app_cli"] = codex_cli.app_cli_path
    if codex_cli.recommended_path is not None:
        report_paths["codex_recommended_cli"] = codex_cli.recommended_path
    if configured_codex_cli:
        report_paths["codex_configured_cli"] = Path(configured_codex_cli)
    if effective_codex_cli:
        report_paths["codex_effective_cli"] = Path(effective_codex_cli)
    return CodexDoctorReport(
        ok=ok,
        checks=checks,
        stop_trace=trace,
        paths=report_paths,
        messages=(
            _doctor_messages(checks=checks, paths=paths, trigger_strategy=trigger_strategy)
            + _wiki_root_messages(resolution=wiki_root_resolution)
            + plugin_registry.messages
            + workspace_skips.messages
            + [hook_summary_line(trace)]
            + _codex_cli_recovery_messages(
                configured_codex_cli=configured_codex_cli,
                effective_codex_cli=effective_codex_cli,
            )
            + _summary_messages(
                summary_mode=summary_mode,
                selected_codex_cli=selected_codex_cli,
                selected_codex_cli_kind=selected_codex_cli_kind,
                summary_smoke=summary_smoke,
            )
            + _codex_service_tier_messages(codex_home_path / "config.toml")
            + codex_cli.messages
        ),
    )


def _setup_trigger_strategy_message(trigger_strategy: str) -> str:
    if trigger_strategy == "hook-enqueue":
        return "The trusted Stop hook only enqueues durable work; a hidden singleton worker performs finalization."
    if trigger_strategy == "hook-primary":
        return (
            "The legacy synchronous hook-primary strategy remains configured; set the canonical trigger_strategy "
            "to hook-enqueue after validating the worker migration."
        )
    return f"The installed trigger_strategy={trigger_strategy!r} is unsupported and must be repaired."


def diagnose_codex(
    *,
    codex_home: Path | str | None = None,
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    personal_marketplace_root: Path | str | None = None,
    fix: bool = False,
) -> CodexDiagnosticReport:
    codex_home_path = resolve_codex_home(codex_home)
    project_root_path = _resolve_user_path(project_root)
    report = doctor_codex(codex_home=codex_home_path, project_root=project_root_path, wiki_root=wiki_root)
    issues = [
        f"{name}={status}"
        for name, status in report.checks.items()
        if status in {STATUS_MISSING, STATUS_WARN}
    ]
    actions = _diagnostic_actions(report)
    if fix and not report.ok:
        setup_codex(
            codex_home=codex_home_path,
            project_root=project_root_path,
            wiki_root=wiki_root,
            personal_marketplace_root=personal_marketplace_root,
            install_user_hook=False,
            install_marketplace=True,
            overwrite=True,
        )
        report = doctor_codex(codex_home=codex_home_path, project_root=project_root_path, wiki_root=wiki_root)
        issues = [
            f"{name}={status}"
            for name, status in report.checks.items()
            if status in {STATUS_MISSING, STATUS_WARN}
        ]
        actions = _diagnostic_actions(report)
        actions.append(
            "restart Codex, open Codex app -> Settings -> Hooks, and trust/enable the ACS Stop hook; "
            "CLI /hooks is the alternate review path and hook trust cannot be safely auto-approved"
        )
    return CodexDiagnosticReport(ok=report.ok, issues=issues, actions=actions, doctor_report=report)


def read_codex_local_config(plugin_dir: Path | str) -> dict[str, Any]:
    config_path = Path(plugin_dir).expanduser() / "local_config.json"
    payload = json.loads(config_path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"{config_path} must contain a JSON object")
    return payload


def write_codex_local_config(plugin_dir: Path | str, config: dict[str, Any]) -> dict[str, Any]:
    config_path = Path(plugin_dir).expanduser() / "local_config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = config_path.with_name(f".{config_path.name}.{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(config_path)
    return dict(config)


def update_codex_local_config(plugin_dir: Path | str, updates: dict[str, Any]) -> dict[str, Any]:
    config = read_codex_local_config(plugin_dir)
    config.update(updates)
    return write_codex_local_config(plugin_dir, config)


def _synchronize_codex_config_replicas(paths: dict[str, Path], config: dict[str, Any]) -> None:
    for key in ("personal_marketplace_plugin_dir", "codex_plugin_cache_dir"):
        plugin_dir = paths.get(key)
        if plugin_dir is not None:
            write_codex_local_config(plugin_dir, config)


def _resolved_codex_plugin_cache_dir(staged_cache_dir: Path | str, *, plugin_dir: Path | str) -> Path:
    staged_path = Path(staged_cache_dir)
    manifest = _read_json_object(Path(plugin_dir) / ".codex-plugin" / "plugin.json")
    version = str(manifest.get("version") or "").strip()
    registered_path = staged_path.parent / version if version else staged_path
    if registered_path.is_dir():
        return registered_path
    return staged_path


def default_codex_local_config(*, codex_home: Path | str | None, project_root: Path | str, wiki_root: Path | str | None) -> dict[str, Any]:
    codex_home_path = resolve_codex_home(codex_home)
    project_root_path = _resolve_user_path(project_root)
    wiki_root_config_value, wiki_root_config_source = _wiki_root_config_fields(wiki_root)
    return {
        "project_root": str(project_root_path),
        "wiki_root": wiki_root_config_value,
        "wiki_root_source": wiki_root_config_source,
        "codex_home": str(codex_home_path),
        "canonical_config_path": str(codex_home_path / "plugins" / CODEX_PLUGIN_NAME / "local_config.json"),
        "python_executable": sys.executable,
        "python_path_entries": [str(project_root_path / "src")],
        "hook_event_log_path": str(project_root_path / "data" / "index" / "codex_hook_events.jsonl"),
        "workspace_scope": "all",
        "allowed_workspace_roots": [],
        "trigger_strategy": "hook-enqueue",
        "watcher_fallback": True,
        "hook_timeout_seconds": 110,
        "worker_job_timeout_seconds": 600,
        "worker_lease_seconds": 900,
        "worker_lock_timeout_seconds": 5,
        "worker_lock_contention_retry_seconds": 60,
        "worker_idle_grace_seconds": 1,
        "worker_poll_seconds": 1,
        "worker_heartbeat_seconds": 30,
        "worker_max_attempts": 3,
        "worker_retry_base_seconds": 15,
        "worker_retry_max_seconds": 300,
        "summary_mode": "auto",
        "summary_cache": False,
        "summary_model": None,
        "summary_budget": None,
        "summarizer_command": None,
        "codex_cli_command": None,
        "codex_timeout_seconds": 90,
        "llm_redact": "on",
        "llm_max_input_chars": DEFAULT_LLM_MAX_INPUT_CHARS,
        "llm_allow_code_snippets": "off",
        "llm_path_policy": "redact",
        "wiki_auto_mode": "apply-flexible",
        "wiki_write_judge_mode": "auto",
        "wiki_auto_min_score": 0.85,
    }


def _exists_status(path: Path, *, warn_if_missing: bool = False) -> str:
    if path.exists():
        return STATUS_OK
    return STATUS_WARN if warn_if_missing else STATUS_MISSING


def _local_config_status(*, local_config_path: Path, project_root: Path, wiki_root: Path, codex_home: Path) -> str:
    if not local_config_path.exists():
        return STATUS_MISSING
    try:
        payload = json.loads(local_config_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return STATUS_MISSING
    if not isinstance(payload, dict):
        return STATUS_MISSING
    expected = {
        "project_root": str(project_root),
        "codex_home": str(codex_home),
    }
    for key, value in expected.items():
        if str(payload.get(key) or "") != value:
            return STATUS_WARN
    resolved = resolve_codex_wiki_root(payload)
    if resolved.path != wiki_root:
        return STATUS_WARN
    return STATUS_OK


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _summary_cli_config_status(
    *,
    summary_mode: str,
    configured_codex_cli: str,
    effective_codex_cli: str,
) -> str:
    if summary_mode not in {"auto", "codex-cli", "codex-exec"}:
        return STATUS_SKIPPED
    if configured_codex_cli and not _command_exists(configured_codex_cli):
        return STATUS_WARN
    return STATUS_OK if effective_codex_cli and _command_exists(effective_codex_cli) else STATUS_WARN


def _summary_cli_direct_status(*, summary_mode: str, selected_codex_cli_kind: str) -> str:
    if summary_mode not in {"auto", "codex-cli", "codex-exec"}:
        return STATUS_SKIPPED
    if selected_codex_cli_kind in {"standalone-cli", "direct-app-cli", "versioned-app-cli", "windowsapps-app-bundle"}:
        return STATUS_OK
    return STATUS_WARN


def _selected_codex_cli_kind(command: str) -> str:
    if not command:
        return "missing"
    command_path = Path(command).expanduser()
    resolved: Path | None
    if command_path.is_absolute() or command_path.parent != Path("."):
        resolved = command_path
    else:
        found = shutil.which(command)
        resolved = Path(found) if found else None
    return classify_codex_cli_path(
        resolved,
        local_app_data=default_local_app_data(),
        windows_apps=default_windows_apps_dir(),
    )


def _codex_summary_smoke_status(
    *,
    summary_mode: str,
    selected_codex_cli: str,
    project_root: Path,
    enabled: bool,
) -> str:
    if summary_mode not in {"auto", "codex-cli", "codex-exec"}:
        return STATUS_SKIPPED
    if not enabled:
        return STATUS_SKIPPED
    if not selected_codex_cli or not _command_exists(selected_codex_cli):
        return STATUS_WARN
    try:
        stdout = CodexExecRuntime(
            codex_command=selected_codex_cli,
            project_root=project_root,
            timeout_seconds=45,
        ).run_text(
            prompt="Return exactly ACS_CODEX_SUMMARY_SMOKE_OK.",
            error_label="codex summary smoke",
        )
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return STATUS_WARN
    return STATUS_OK if "ACS_CODEX_SUMMARY_SMOKE_OK" in stdout else STATUS_WARN


def _register_codex_personal_plugin(
    *,
    codex_cli: Path | None,
    project_root: Path,
    codex_home: Path,
    enabled: bool,
) -> list[str]:
    if not enabled:
        return ["Codex plugin registry registration skipped because personal marketplace install is disabled."]
    if codex_cli is None:
        return [
            (
                "Codex plugin registry registration skipped because no Codex CLI was detected; "
                f"run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}` after Codex is available."
            )
        ]
    try:
        result = subprocess.run(
            [str(codex_cli), "plugin", "add", CODEX_PERSONAL_PLUGIN_ID, "--json"],
            cwd=str(project_root),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            env={**os.environ, "CODEX_HOME": str(codex_home)},
            timeout=45,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [
            (
                f"Codex plugin registry registration failed with {codex_cli}: {exc}. "
                f"Run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}` manually."
            )
        ]
    if result.returncode == 0:
        return [f"Codex plugin registered with Codex: {CODEX_PERSONAL_PLUGIN_ID}"]
    detail = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
    return [
        (
            f"Codex plugin registry registration failed for {CODEX_PERSONAL_PLUGIN_ID}: {detail}. "
            f"Run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}` manually."
        )
    ]


def _inspect_codex_plugin_registry(*, selected_codex_cli: str, codex_home: Path) -> CodexPluginRegistryCheck:
    if not selected_codex_cli:
        return CodexPluginRegistryCheck(
            status=STATUS_SKIPPED,
            messages=[
                (
                    "Codex plugin registry: skipped because no Codex CLI is configured or detected; "
                    f"run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}` after Codex is available."
                )
            ],
        )
    if not _command_exists(selected_codex_cli):
        return CodexPluginRegistryCheck(
            status=STATUS_WARN,
            messages=[
                (
                    f"Codex plugin registry: unable to inspect because {selected_codex_cli} does not exist; "
                    f"run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}` after fixing the Codex CLI path."
                )
            ],
        )
    try:
        result = subprocess.run(
            [selected_codex_cli, "plugin", "list"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            env={**os.environ, "CODEX_HOME": str(codex_home)},
            timeout=30,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return CodexPluginRegistryCheck(
            status=STATUS_WARN,
            messages=[
                (
                    f"Codex plugin registry: unable to inspect plugin list with {selected_codex_cli}: {exc}. "
                    f"Run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}` if the plugin browser shows it as not installed."
                )
            ],
        )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
        return CodexPluginRegistryCheck(
            status=STATUS_WARN,
            messages=[
                (
                    f"Codex plugin registry: `codex plugin list` failed: {detail}. "
                    f"Run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}` if the plugin browser shows it as not installed."
                )
            ],
        )
    line = _codex_personal_plugin_line(result.stdout)
    if line is None:
        return CodexPluginRegistryCheck(
            status=STATUS_MISSING,
            messages=[
                (
                    f"Codex plugin registry: {CODEX_PERSONAL_PLUGIN_ID} was not found in `codex plugin list`; "
                    f"run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}`."
                )
            ],
        )
    normalized = line.lower()
    if "not installed" in normalized:
        return CodexPluginRegistryCheck(
            status=STATUS_MISSING,
            messages=[
                (
                    f"Codex plugin registry: {CODEX_PERSONAL_PLUGIN_ID} is listed as not installed; "
                    f"run `codex plugin add {CODEX_PERSONAL_PLUGIN_ID}`."
                )
            ],
        )
    if "installed" in normalized:
        return CodexPluginRegistryCheck(
            status=STATUS_OK,
            messages=[f"Codex plugin registry: {CODEX_PERSONAL_PLUGIN_ID} is installed/enabled."],
        )
    return CodexPluginRegistryCheck(
        status=STATUS_WARN,
        messages=[f"Codex plugin registry: {CODEX_PERSONAL_PLUGIN_ID} has an unrecognized status line: {line}"],
    )


def _codex_personal_plugin_line(output: str) -> str | None:
    for line in output.splitlines():
        if CODEX_PERSONAL_PLUGIN_ID in line:
            return line.strip()
    return None


def _inspect_recent_workspace_guard_skips(
    *,
    project_root: Path,
    local_config: dict[str, Any] | None = None,
) -> CodexHookWorkspaceSkipCheck:
    event_log_path = project_root / "data" / "index" / "codex_hook_events.jsonl"
    if not event_log_path.exists():
        return CodexHookWorkspaceSkipCheck(status=STATUS_OK)
    try:
        lines = event_log_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        return CodexHookWorkspaceSkipCheck(
            status=STATUS_WARN,
            messages=[f"Codex hook event log could not be inspected: {exc}"],
        )
    matching_records: list[dict[str, Any]] = []
    for line in lines[-50:]:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("hook_event_name", "Stop") != "Stop":
            continue
        detail = str(record.get("detail") or "")
        if record.get("status") == "enqueued":
            # An enqueue proves the legacy synchronous guard was replaced.
            matching_records = [r for r in matching_records if r.get("detail") != "cwd outside configured project_root"]
        if record.get("status") != "skipped" or "cwd outside configured" not in detail:
            continue
        if record.get("workspace_excluded") is True:
            continue
        cwd = record.get("cwd")
        if (detail == "cwd outside configured project_root" or not cwd
                or _workspace_is_allowed(local_config or {}, cwd=cwd, project_root=project_root)):
            matching_records.append(record)
    if not matching_records:
        return CodexHookWorkspaceSkipCheck(status=STATUS_OK)
    latest = matching_records[-1]
    return CodexHookWorkspaceSkipCheck(
        status=STATUS_WARN,
        messages=[
            (
                f"Codex hook workspace guard: {len(matching_records)} recent Stop hook skip(s) found; "
                f"latest detail={latest.get('detail')}, cwd={latest.get('cwd')}. "
                "Review workspace_scope and allowed_workspace_roots in local_config.json."
            )
        ],
    )


def _command_exists(command: str) -> bool:
    command_path = Path(command).expanduser()
    if command_path.is_absolute() or command_path.parent != Path("."):
        return command_path.exists()
    return shutil.which(command) is not None


def _codex_service_tier_status(config_path: Path) -> str:
    return STATUS_WARN if _codex_service_tier_value(config_path) == "default" else STATUS_OK


def _codex_service_tier_value(config_path: Path) -> str | None:
    if not config_path.exists():
        return None
    try:
        payload = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    value = payload.get("service_tier") if isinstance(payload, dict) else None
    return str(value).strip().lower() if value is not None else None


def _hooks_json_has_acs_stop_hook(hooks_path: Path, *, bundled: bool = False) -> bool:
    if not hooks_path.exists():
        return False
    try:
        payload = json.loads(hooks_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return False
    hooks = payload.get("hooks", {}) if isinstance(payload, dict) else {}
    stop_groups = hooks.get("Stop", []) if isinstance(hooks, dict) else []
    if not isinstance(stop_groups, list):
        return False
    for group in stop_groups:
        if not isinstance(group, dict):
            continue
        handlers = group.get("hooks")
        if not isinstance(handlers, list):
            continue
        for handler in handlers:
            if not isinstance(handler, dict):
                continue
            command_text = f"{handler.get('command', '')} {handler.get('commandWindows', '')}"
            if "codex_stop_finalize.py" in command_text and (
                CODEX_PLUGIN_NAME in command_text or (bundled and "PLUGIN_ROOT" in command_text)
            ):
                return True
    return False


def _data_dir_writable_status(project_root: Path) -> str:
    try:
        data_dir = project_root / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".acs-write-test"
        probe.write_text("ok\n", encoding="utf-8")
        probe.unlink()
    except OSError:
        return STATUS_MISSING
    return STATUS_OK


def _worker_heartbeat_status(status: dict[str, Any], *, lease_seconds: Any) -> str:
    if not status:
        return STATUS_WARN
    heartbeat_value = str(status.get("heartbeat_at") or "").strip()
    try:
        heartbeat = datetime.fromisoformat(heartbeat_value)
    except ValueError:
        return STATUS_WARN
    if heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=timezone.utc)
    worker_state = str(status.get("status") or "").strip().lower()
    if worker_state == "idle":
        return STATUS_OK
    if worker_state not in {"running", "processing", "waiting-retry"}:
        return STATUS_WARN
    try:
        lease = float(lease_seconds)
    except (TypeError, ValueError):
        lease = 900.0
    stale_after = max(120.0, lease * 2.0)
    age = (datetime.now(timezone.utc) - heartbeat).total_seconds()
    return STATUS_WARN if age > stale_after else STATUS_OK


def _doctor_messages(*, checks: dict[str, str], paths: dict[str, Any], trigger_strategy: str) -> list[str]:
    _ = checks
    messages = [
        f"Codex source SQLite: {paths['codex_sqlite']}",
        f"Codex rollout JSONL root: {paths['codex_rollouts']}",
        f"LLM Wiki root: {paths['llm_wiki_root']}",
        f"ACS artifacts: {paths['acs_artifacts']}",
        "Hook trust: restart Codex, open Codex app -> Settings -> Hooks, review the ACS Stop hook, then trust/enable it; CLI /hooks is the alternate path.",
        "Hook trust is separate from Full Access, approval mode, and sandbox permissions.",
    ]
    if trigger_strategy == "hook-enqueue":
        messages.append(
            "Stop hook strategy: plugin hook durably enqueues work; a singleton worker finalizes it off the hook path."
        )
    elif trigger_strategy == "hook-primary":
        messages.append(
            "Stop hook strategy: legacy synchronous hook-primary is still configured; migrate to hook-enqueue to keep finalization off the hook path."
        )
    else:
        messages.append(f"Stop hook strategy: unsupported value {trigger_strategy!r}; configure hook-enqueue.")
    messages.append("codex-watch remains an explicit fallback/backfill tool and does not run automatically.")
    return messages


def _wiki_root_messages(*, resolution: CodexWikiRootResolution) -> list[str]:
    return [
        f"LLM Wiki root source: {resolution.source}",
        f"LLM Wiki root configured value: {resolution.raw_value}",
        f"LLM Wiki effective root: {resolution.path}" if resolution.path is not None else "LLM Wiki effective root: unresolved",
    ]


def _codex_cli_recovery_messages(*, configured_codex_cli: str, effective_codex_cli: str) -> list[str]:
    if (
        not configured_codex_cli
        or not effective_codex_cli
        or _command_exists(configured_codex_cli)
        or Path(configured_codex_cli) == Path(effective_codex_cli)
    ):
        return []
    return [
        (
            f"Configured Codex CLI is stale: {configured_codex_cli}. "
            f"Runtime recovered with the current Codex app CLI: {effective_codex_cli}"
        )
    ]


def _summary_messages(
    *,
    summary_mode: str,
    selected_codex_cli: str,
    selected_codex_cli_kind: str,
    summary_smoke: bool,
) -> list[str]:
    if summary_mode not in {"auto", "codex-cli", "codex-exec"}:
        return ["Codex summary smoke: skipped because summary_mode is not auto/codex-cli."]
    messages = [
        f"Codex summary mode: {summary_mode}",
        f"Codex summary CLI: {selected_codex_cli or '<not configured or detected>'}",
        f"Codex summary CLI kind: {selected_codex_cli_kind}",
    ]
    if summary_smoke:
        messages.append("Codex summary smoke: requested; doctor-codex attempted a read-only codex exec token check.")
    else:
        messages.append("Codex summary smoke: not run; pass --summary-smoke to test signed-in codex exec access.")
    return messages


def _codex_service_tier_messages(config_path: Path) -> list[str]:
    if _codex_service_tier_value(config_path) != "default":
        return []
    return [
        (
            f"Codex config compatibility: {config_path} sets service_tier=\"default\". "
            "Current Codex expects a supported tier such as fast/flex, or omit service_tier for the standard behavior."
        )
    ]


def _diagnostic_actions(report: CodexDoctorReport) -> list[str]:
    actions: list[str] = []
    checks = report.checks
    if checks.get("wiki_config_exists") == STATUS_MISSING:
        actions.append("run setup-codex or init-wiki to create the LLM Wiki skeleton")
    if checks.get("codex_plugin_installed") == STATUS_MISSING or checks.get("codex_local_config_exists") == STATUS_MISSING:
        actions.append("run setup-codex to reinstall the Codex plugin and local_config.json")
    if checks.get("hook_primary_installed") == STATUS_MISSING:
        actions.append("run setup-codex to install the plugin Stop hook before considering user hook fallback")
    if checks.get("codex_plugin_registered") == STATUS_MISSING:
        actions.append(f"run codex plugin add {CODEX_PERSONAL_PLUGIN_ID} to register the personal ACS plugin")
    if checks.get("codex_hook_recent_workspace_skips") == STATUS_WARN:
        actions.append("review workspace_scope and allowed_workspace_roots in the installed plugin local_config.json")
    if checks.get("codex_cli_available") == STATUS_WARN:
        actions.append("install or locate the Windows Codex app CLI; if PATH codex is an npm shim, use the direct app CLI path")
    if checks.get("codex_summary_cli_config") == STATUS_WARN:
        actions.append("set config-codex codex_cli_command to the direct codex.exe path reported by doctor-codex")
    if checks.get("codex_summary_cli_direct") == STATUS_WARN:
        actions.append("avoid npm or unknown codex shims for summary_mode=auto; pin a direct codex.exe path in local_config.json")
    if checks.get("codex_summary_smoke") == STATUS_WARN:
        actions.append("run doctor-codex --summary-smoke after fixing Codex CLI auth/path/config")
    if checks.get("codex_config_service_tier") == STATUS_WARN:
        actions.append('remove service_tier = "default" from ~/.codex/config.toml or change it to a supported value such as "fast" or "flex"')
    if checks.get("codex_user_hook_installed") == STATUS_WARN:
        actions.append("run setup-codex to restore the bundled Stop hook, or use --install-user-hook for user-hook mode")
    if checks.get("codex_state_sqlite_exists") == STATUS_WARN:
        actions.append("start Codex once so %USERPROFILE%\\.codex\\state_5.sqlite exists")
    if checks.get("codex_rollout_jsonl_exists") == STATUS_WARN:
        actions.append("run at least one Codex thread so sessions\\...\\rollout-*.jsonl exists")
    if checks.get("obsidian_available") == STATUS_WARN:
        actions.append("optional: install Obsidian and open the LLM Wiki root as a vault")
    actions.append(
        "restart Codex, open Codex app -> Settings -> Hooks, and trust/enable the ACS Stop hook; "
        "CLI /hooks is the alternate review path and hook trust cannot be safely auto-approved"
    )
    return actions
