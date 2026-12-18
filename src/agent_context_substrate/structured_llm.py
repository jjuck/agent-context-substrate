"""Structured calls to the local LLM CLIs, trying the other one when the first fails."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path


LLM_MODES = ("auto", "codex-cli", "claude-cli")


def build_structured_llm(
    *,
    mode: str,
    project_root: Path | str,
    codex_command: str | Path | None = None,
    claude_command: str | Path | None = None,
    timeout_seconds: int = 900,
) -> Callable[[str, dict[str, object], str], dict[str, object]] | None:
    """``llm(prompt, schema, label)``, or None when the wanted CLI is not installed.

    ``auto`` starts with the CLI that setup-claude chose (Codex without that setup).
    """

    from .claude_exec import DEFAULT_CLAUDE_MODEL, ClaudeExecRuntime, resolve_claude_command
    from .codex_cli import resolve_codex_command
    from .codex_exec import CodexExecRuntime
    from .query_expansion import _installed_claude_settings

    if mode not in LLM_MODES:
        raise ValueError(f"unsupported LLM mode {mode!r}; expected one of {LLM_MODES}")
    installed = _installed_claude_settings()
    claude_command = claude_command or installed.get("claude_cli_command")
    order = {"codex-cli": ["codex"], "claude-cli": ["claude"]}.get(mode)
    if order is None:
        order = ["claude", "codex"] if installed.get("llm_cli") == "claude" else ["codex", "claude"]
    runtimes: list[CodexExecRuntime | ClaudeExecRuntime] = []
    for name in order:
        if name == "codex" and resolve_codex_command(codex_command):
            runtimes.append(
                CodexExecRuntime(
                    codex_command=codex_command,
                    project_root=project_root,
                    timeout_seconds=timeout_seconds,
                    reasoning_effort="medium",
                )
            )
        if name == "claude" and resolve_claude_command(claude_command):
            runtimes.append(
                ClaudeExecRuntime(
                    claude_command=claude_command,
                    project_root=project_root,
                    timeout_seconds=timeout_seconds,
                    model=installed.get("claude_model") or DEFAULT_CLAUDE_MODEL,
                )
            )
    if not runtimes:
        return None

    def call(prompt: str, schema: dict[str, object], label: str) -> dict[str, object]:
        errors: list[str] = []
        for runtime in runtimes:
            try:
                return runtime.run_structured(
                    prompt=prompt, schema=schema, schema_filename="wiki-compile-schema.json", error_label=label
                )
            except Exception as exc:  # noqa: BLE001 - not logged in, usage limit, timeout: try the other CLI
                errors.append(str(exc)[:300])
        raise RuntimeError("; ".join(errors))

    return call
