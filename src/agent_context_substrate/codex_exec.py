from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import re
import subprocess
import time

from .codex_cli import resolve_codex_command
from .token_telemetry import TokenAttempt, telemetry_context


CodexRunner = Callable[..., subprocess.CompletedProcess[str]]

# Without --model, codex exec picks the most capable and most expensive model.
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
MAX_ARGUMENT_PROMPT_CHARS = 20_000
WORKER_TEMP_PREFIX = ".acs-codex-worker-"
# A worker run is bounded by its timeout (seconds to minutes); anything this old is a leftover.
STALE_WORKER_TEMP_SECONDS = 6 * 60 * 60


def sweep_stale_worker_dirs(
    project_root: Path | str,
    *,
    max_age_seconds: float = STALE_WORKER_TEMP_SECONDS,
    now: float | None = None,
) -> list[Path]:
    """Remove schema temp dirs left behind by killed or interrupted workers; never raises.

    Only a real directory (not a link) named ``.acs-codex-worker-*`` that is older than
    ``max_age_seconds`` and holds nothing but regular ``*.json`` files is removed, so a
    directory that is in use or holds anything else is left alone.
    """

    removed: list[Path] = []
    current = time.time() if now is None else now
    try:
        candidates = list(Path(project_root).glob(f"{WORKER_TEMP_PREFIX}*"))
    except OSError:
        return removed
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_dir() or current - path.stat().st_mtime < max_age_seconds:
                continue
            entries = list(path.iterdir())
            if any(entry.is_symlink() or not entry.is_file() or entry.suffix != ".json" for entry in entries):
                continue
            for entry in entries:
                entry.unlink()
            path.rmdir()
            removed.append(path)
        except OSError:
            continue
    return removed


class CodexExecRuntime:
    """Run isolated Codex workers behind one structured execution interface."""

    def __init__(
        self,
        *,
        codex_command: str | None = None,
        project_root: Path | str,
        timeout_seconds: int = 90,
        model: str | None = DEFAULT_CODEX_MODEL,
        reasoning_effort: str = "low",
        on_usage: Callable[[dict[str, int]], None] | None = None,
        runner: CodexRunner | None = None,
    ) -> None:
        self.reasoning_effort = reasoning_effort
        self.on_usage = on_usage
        self.codex_command = codex_command
        self.project_root = Path(project_root).expanduser()
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.model = model
        self.runner = runner or subprocess.run

    def run_structured(
        self,
        *,
        prompt: str,
        schema: dict[str, object],
        schema_filename: str,
        error_label: str,
    ) -> dict[str, object]:
        self.project_root.mkdir(parents=True, exist_ok=True)
        sweep_stale_worker_dirs(self.project_root)
        # On Windows a lingering codex child can still hold the schema file; a failed cleanup must
        # not turn a successful run into an error (the next sweep removes the leftover).
        with TemporaryDirectory(
            prefix=WORKER_TEMP_PREFIX, dir=self.project_root, ignore_cleanup_errors=True
        ) as temp_dir:
            schema_path = Path(temp_dir) / Path(schema_filename).name
            schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
            result = self._run(
                prompt=prompt,
                schema_path=schema_path,
                error_label=error_label,
                timeout_seconds=self.timeout_seconds,
            )
        if self.on_usage is not None:
            self.on_usage(codex_token_usage(result.stdout))
        return parse_codex_exec_json_payload(result.stdout, error_label=error_label)

    def run_text(self, *, prompt: str, error_label: str, timeout_seconds: int | None = None) -> str:
        result = self._run(
            prompt=prompt,
            schema_path=None,
            error_label=error_label,
            timeout_seconds=timeout_seconds or self.timeout_seconds,
        )
        return result.stdout

    def build_command(self, *, prompt: str, schema_path: Path | None = None) -> list[str]:
        # No service_tier: the standard speed. "fast" uses up the plan sooner and nobody waits for these runs.
        command = [
            self._command_for_execution(),
            "exec",
            "--ephemeral",
            "--ignore-rules",
            "--ignore-user-config",
            "-C",
            str(self.project_root),
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "-c",
            "approval_policy=never",
            "-c",
            f"model_reasoning_effort={self.reasoning_effort}",
            "-c",
            "features.hooks=false",
        ]
        if schema_path is not None:
            command.extend(["--json", "--output-schema", str(schema_path)])
        if self.model:
            command.extend(["--model", self.model])
        command.append(prompt)
        return command

    def _run(
        self,
        *,
        prompt: str,
        schema_path: Path | None,
        error_label: str,
        timeout_seconds: int,
    ) -> subprocess.CompletedProcess[str]:
        # Windows limits a command line to 32,767 characters; longer prompts go through stdin ("-").
        by_stdin = len(prompt) > MAX_ARGUMENT_PROMPT_CHARS
        command = self.build_command(prompt="-" if by_stdin else prompt, schema_path=schema_path)
        # Otherwise an inherited open stdin makes codex wait for more input.
        stdin: dict[str, object] = {"input": prompt} if by_stdin else {"stdin": subprocess.DEVNULL}
        with TokenAttempt(provider="codex", model=self.model, prompt=prompt,
                          label=error_label, schema=schema_path.read_text(encoding="utf-8") if schema_path else None) as attempt:
            result = self.runner(
                command,
                cwd=str(self.project_root),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                **stdin,
                timeout=timeout_seconds,
                check=False,
                shell=False,
                env=codex_exec_environment(),
            )
            usage, complete = _codex_token_usage(result.stdout)
            attempt.usage(usage, complete=complete)
            if result.returncode != 0:
                attempt.event["status"] = "error"
            elif schema_path is not None:
                try:
                    parse_codex_exec_json_payload(result.stdout, error_label=error_label)
                except ValueError:
                    attempt.event["status"] = "error"
        if result.returncode != 0:
            detail = _codex_error_message(result.stdout) or result.stderr.strip() or result.stdout.strip()
            if self.model == DEFAULT_CODEX_MODEL and _UNAVAILABLE_MODEL.search(detail):
                # Our default, not the user's choice: an account without it uses the CLI's own model.
                self.model = None
                with telemetry_context(fallback=True, retry=True, attempt=2):
                    return self._run(
                        prompt=prompt, schema_path=schema_path, error_label=error_label, timeout_seconds=timeout_seconds
                    )
            raise RuntimeError(f"{error_label} failed with exit_code={result.returncode}: {detail}")
        return result

    def _command_for_execution(self) -> str:
        command = resolve_codex_command(self.codex_command)
        if command:
            return command
        raise RuntimeError("codex worker unavailable: codex command was not found")


def codex_token_usage(stdout: str) -> dict[str, int]:
    """Tokens of a ``--json`` run; ``cached`` is the part of ``input`` read from the prompt cache."""
    usage, complete = _codex_token_usage(stdout)
    return usage if complete else {}


def _codex_token_usage(stdout: str) -> tuple[dict[str, int], bool]:
    usages: list[dict[str, object]] = []
    turn_open = False
    incomplete = False
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.started":
            # An earlier started turn has no recorded terminal event.
            incomplete = incomplete or turn_open
            turn_open = True
            continue
        if kind == "turn.failed":
            incomplete = True
            turn_open = False
            continue
        if kind != "turn.completed":
            continue
        turn_open = False
        raw_usage = event.get("usage")
        usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
        total, cached = usage.get("input_tokens"), usage.get("cached_input_tokens")
        if type(total) is int and total >= 0 and type(cached) is int and cached > total:
            usage.pop("cached_input_tokens")
        usages.append(usage)
    keys = {"input": "input_tokens", "cached": "cached_input_tokens", "output": "output_tokens"}
    # Turn usage is incremental. If any turn lacks a field, its aggregate is unknown.
    totals = {
        name: sum(usage[key] for usage in usages)
        for name, key in keys.items()
        if usages and all(type(usage.get(key)) is int and usage[key] >= 0 for usage in usages)
    }
    return totals, not (incomplete or turn_open)



_UNAVAILABLE_MODEL = re.compile(r"\bmodel\b.*\b(?:not supported|not found|does not exist|no longer available)", re.IGNORECASE)


def _codex_error_message(stdout: str) -> str:
    """The last error event of a --json run (e.g. a usage limit); stderr only says it read stdin."""

    message = ""
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "error" and isinstance(event.get("message"), str):
            message = event["message"]
        error = event.get("error")
        if event.get("type") == "turn.failed" and isinstance(error, dict) and isinstance(error.get("message"), str):
            message = error["message"]
    return message.strip()


def codex_exec_environment() -> dict[str, str]:
    env = dict(os.environ)
    env["AGENT_CONTEXT_SUBSTRATE_CODEX_WORKER"] = "1"
    env["AGENT_CONTEXT_SUBSTRATE_CODEX_SUMMARY"] = "1"
    return env


def parse_codex_exec_json_payload(stdout: str, *, error_label: str) -> dict[str, object]:
    stripped = stdout.strip()
    if not stripped:
        raise ValueError(f"{error_label} returned empty stdout")
    try:
        direct_payload = _parse_json_text_object(stripped)
    except (ValueError, json.JSONDecodeError):
        direct_payload = None
    if direct_payload is not None and not _looks_like_codex_event(direct_payload):
        return direct_payload

    last_agent_text: str | None = None
    for line in stripped.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            last_agent_text = str(item["text"])
            continue
        if event.get("type") == "agent_message" and isinstance(event.get("text"), str):
            last_agent_text = str(event["text"])
    if last_agent_text is None:
        raise ValueError(f"{error_label} JSONL output did not include an agent_message item")
    return _parse_json_text_object(last_agent_text)


def _looks_like_codex_event(payload: dict[str, object]) -> bool:
    event_type = str(payload.get("type") or "")
    return event_type in {"thread.started", "turn.started", "turn.completed", "item.started", "item.completed"}


def _parse_json_text_object(text: str) -> dict[str, object]:
    parsed = json.loads(_strip_json_fence(text))
    if not isinstance(parsed, dict):
        raise ValueError("codex worker must return a JSON object")
    return parsed


def _strip_json_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()
