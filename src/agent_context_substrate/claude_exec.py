"""Run Claude Code (``claude -p``) as an isolated, tool-less structured LLM worker.

Mirrors :class:`~agent_context_substrate.codex_exec.CodexExecRuntime` so summaries and
the wiki write judge can run on Claude Code instead of (or before) the Codex CLI.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import json
import os
import re
import shutil
import subprocess

from .token_telemetry import TokenAttempt

ClaudeRunner = Callable[..., subprocess.CompletedProcess[str]]

CLAUDE_CLI_ENV = "ACS_CLAUDE_CLI"
CLAUDE_WORKER_ENV = "AGENT_CONTEXT_SUBSTRATE_CLAUDE_WORKER"
DEFAULT_CLAUDE_MODEL = "sonnet"

_WORKER_SYSTEM_PROMPT = (
    "You are a non-interactive summarization worker for Agent Context Substrate. "
    "Use only the JSON request in the user message as evidence. Do not ask questions, "
    "do not use tools, and return exactly the structured output the schema requires."
)
# Hooks off: the worker must not trigger the user's Stop hook (which would queue the
# worker's own run for finalization). Plain JSON so it works on every platform.
_WORKER_SETTINGS = json.dumps({"disableAllHooks": True})


def resolve_claude_command(command: str | Path | None = None) -> str | None:
    """Explicit command, then ``ACS_CLAUDE_CLI``, then ``claude`` on PATH, then ~/.local/bin."""

    for candidate in (command, os.environ.get(CLAUDE_CLI_ENV)):
        text = str(candidate or "").strip()
        if not text:
            continue
        path = Path(text).expanduser()
        if path.is_file():
            return str(path)
        found = shutil.which(text) or _updated_app_command(path)
        if found:
            return found
    found = shutil.which("claude")
    if found:
        return found
    for name in ("claude.exe", "claude"):
        path = Path.home() / ".local" / "bin" / name
        if path.is_file():
            return str(path)
    return None


def _updated_app_command(path: Path) -> str | None:
    """The desktop app keeps its CLI in ``claude-code/<version>/[<hash>/]`` and moves it with every update."""

    root = next((parent for parent in path.parents if parent.name == "claude-code"), None)
    if root is None or path.name.lower() not in {"claude.exe", "claude"}:
        return None

    def version(candidate: Path) -> tuple[int, ...]:
        return tuple(int(part) for part in re.findall(r"\d+", candidate.relative_to(root).parts[0]))

    found = [item for pattern in (f"*/{path.name}", f"*/*/{path.name}") for item in root.glob(pattern) if item.is_file()]
    return str(max(found, key=version)) if found else None


def claude_cli_available(command: str | Path | None = None) -> bool:
    return resolve_claude_command(command) is not None


class ClaudeExecRuntime:
    """Run ``claude -p`` with no tools, no hooks, no MCP servers and no saved session."""

    def __init__(
        self,
        *,
        claude_command: str | Path | None = None,
        project_root: Path | str,
        timeout_seconds: int = 90,
        model: str | None = DEFAULT_CLAUDE_MODEL,
        effort: str | None = None,
        on_usage: Callable[[dict[str, int]], None] | None = None,
        runner: ClaudeRunner | None = None,
    ) -> None:
        self.effort = effort
        self.on_usage = on_usage
        self.claude_command = claude_command
        self.project_root = Path(project_root).expanduser()
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.model = model
        self.runner = runner or subprocess.run

    def run_structured(
        self,
        *,
        prompt: str,
        schema: dict[str, object],
        error_label: str,
        schema_filename: str | None = None,  # accepted for CodexExecRuntime parity
    ) -> dict[str, object]:
        payload = self._run(prompt=prompt, schema=schema, error_label=error_label)
        structured = payload.get("structured_output")
        if isinstance(structured, dict):
            return structured
        result = payload.get("result")
        if isinstance(result, str):
            try:
                parsed = json.loads(result)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
        raise RuntimeError(f"{error_label} returned no structured output")

    def run_text(self, *, prompt: str, error_label: str) -> str:
        payload = self._run(prompt=prompt, schema=None, error_label=error_label)
        return str(payload.get("result") or "")

    def build_command(self, *, schema: dict[str, object] | None = None) -> list[str]:
        command = [
            self._command_for_execution(),
            "-p",
            "--output-format",
            "json",
            "--no-session-persistence",
            "--tools",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--settings",
            _WORKER_SETTINGS,
            "--system-prompt",
            _WORKER_SYSTEM_PROMPT,
        ]
        if schema is not None:
            command.extend(["--json-schema", json.dumps(schema, ensure_ascii=False, separators=(",", ":"))])
        if self.model:
            command.extend(["--model", self.model])
        if self.effort:
            command.extend(["--effort", self.effort])
        return command

    def _run(self, *, prompt: str, schema: dict[str, object] | None, error_label: str) -> dict[str, object]:
        command = self.build_command(schema=schema)
        self.project_root.mkdir(parents=True, exist_ok=True)
        # The prompt goes through stdin: requests can exceed the Windows command-line limit.
        with TokenAttempt(provider="claude", model=self.model, prompt=prompt, label=error_label, schema=schema) as attempt:
            result = self.runner(
                command,
                input=prompt,
                cwd=str(self.project_root),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
                env=claude_exec_environment(),
            )
            payload = _parse_result(result.stdout)
            if payload is None:
                detail = result.stderr.strip() or result.stdout.strip()
                raise RuntimeError(f"{error_label} failed with exit_code={result.returncode}: {detail[:500]}")
            attempt.usage(claude_token_usage(payload))
            if payload.get("is_error") or result.returncode != 0:
                detail = str(payload.get("result") or payload.get("subtype") or result.stderr.strip())
                raise RuntimeError(f"{error_label} failed with exit_code={result.returncode}: {detail[:500]}")
            if self.on_usage is not None:
                self.on_usage(claude_token_usage(payload))
            if schema is not None and not isinstance(payload.get("structured_output"), dict):
                try:
                    valid = isinstance(json.loads(str(payload.get("result") or "")), dict)
                except ValueError:
                    valid = False
                if not valid:
                    attempt.event["status"] = "error"
            return payload

    def _command_for_execution(self) -> str:
        command = resolve_claude_command(self.claude_command)
        if command:
            return command
        raise RuntimeError("claude worker unavailable: claude command was not found")


# Set inside a Claude Code session and inherited by hooks; Claude Code refuses to start
# ("cannot be launched inside another Claude Code session") while they are present.
_CLAUDE_SESSION_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


def claude_exec_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _CLAUDE_SESSION_MARKERS}
    env[CLAUDE_WORKER_ENV] = "1"
    env["AGENT_CONTEXT_SUBSTRATE_CODEX_SUMMARY"] = "1"
    return env


def claude_token_usage(payload: dict[str, object]) -> dict[str, int]:
    """Tokens of a result in the form of ``codex_token_usage``: ``input`` includes the cached part."""

    raw = payload.get("usage")
    usage = raw if isinstance(raw, dict) else {}

    def count(key: str) -> int | None:
        value = usage.get(key)
        return value if type(value) is int and value >= 0 else None

    parts = [count(key) for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    result: dict[str, int] = {}
    if all(value is not None for value in parts):
        result["input"] = sum(parts)
    if (creation := count("cache_creation_input_tokens")) is not None:
        result["cache_creation"] = creation
    if (cached := count("cache_read_input_tokens")) is not None:
        result["cached"] = cached
    if (output := count("output_tokens")) is not None:
        result["output"] = output
    return result



def _parse_result(stdout: str) -> dict[str, object] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        # Tolerate stray lines before the result object.
        for line in reversed(text.splitlines()):
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            break
        else:
            return None
    if isinstance(payload, list):
        payload = next((item for item in reversed(payload) if isinstance(item, dict) and item.get("type") == "result"), None)
    return payload if isinstance(payload, dict) else None
