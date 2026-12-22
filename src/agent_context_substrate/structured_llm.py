"""Structured calls to the local LLM CLIs, with a model and effort per stage.

Without an explicit model Codex picks its most capable, most expensive one. Reading is
most of the calls: haiku finds most of what sonnet finds, and gpt-6.2-sol nearly all of
what gpt-6.3-astra finds, but gpt-6-luna missed most facts in two of three conversations.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
import threading

from .token_telemetry import telemetry_context
from .token_budget import BudgetExceeded


LLM_MODES = ("auto", "codex-cli", "claude-cli")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
StructuredCall = Callable[[str, dict[str, object], str], dict[str, object]]


@dataclass(frozen=True)
class StageModel:
    model: str | None  # None: the CLI's own default
    effort: str


# (stage, cli) -> model. The stage is the label that wiki_evidence and wiki_compile pass.
STAGE_LABELS = {"read": "wiki evidence", "write": "wiki page", "check": "wiki check"}
DEFAULT_STAGE_MODELS: dict[tuple[str, str], StageModel] = {
    ("read", "codex"): StageModel("gpt-6.2-sol", "low"),
    ("write", "codex"): StageModel("gpt-6.2-sol", "medium"),
    ("check", "codex"): StageModel("gpt-6.2-sol", "low"),
    ("read", "claude"): StageModel("haiku", "low"),
    ("write", "claude"): StageModel("sonnet", "medium"),
    ("check", "claude"): StageModel("sonnet", "low"),
}


def parse_stage_models(values: Iterable[str]) -> dict[tuple[str, str], StageModel]:
    """Defaults with ``STAGE:CLI=MODEL[@EFFORT]`` applied; model ``default`` leaves it to the CLI."""

    models = dict(DEFAULT_STAGE_MODELS)
    for value in values:
        target, separator, choice = value.partition("=")
        stage, _colon, cli = target.strip().partition(":")
        model, _at, effort = choice.strip().partition("@")
        key = (stage, cli)
        if not separator or not model or key not in models or (effort and effort not in EFFORTS):
            raise ValueError(
                f"unusable --model {value!r}; expected STAGE:CLI=MODEL[@EFFORT] with STAGE {'|'.join(STAGE_LABELS)}, "
                f"CLI codex|claude and EFFORT {'|'.join(EFFORTS)}"
            )
        models[key] = StageModel(None if model == "default" else model, effort or models[key].effort)
    return models


@dataclass
class LLMUsage:
    """Calls and tokens per stage and model, as the CLIs report them."""

    totals: dict[tuple[str, str], dict[str, int]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, stage: str, model: str, usage: dict[str, int]) -> None:
        with self._lock:
            total = self.totals.setdefault((stage, model), {"calls": 0, "input": 0, "cached": 0, "output": 0})
            total["calls"] += 1
            for key in ("input", "cached", "output"):
                if key in usage:
                    total[key] += usage[key]
                else:
                    total[f"{key}_missing"] = total.get(f"{key}_missing", 0) + 1

    def lines(self) -> list[str]:
        def value(total: dict[str, int], key: str) -> str:
            missing = total.get(f"{key}_missing", 0)
            return f"unknown({missing}/{total['calls']} missing)" if missing else str(total[key])

        return [
            f"usage stage={stage} model={model} calls={total['calls']} input={value(total, 'input')} "
            f"cached={value(total, 'cached')} output={value(total, 'output')}"
            for (stage, model), total in sorted(self.totals.items())
        ]


def build_structured_llm(
    *,
    mode: str,
    project_root: Path | str,
    codex_command: str | Path | None = None,
    claude_command: str | Path | None = None,
    timeout_seconds: int = 900,
    models: dict[tuple[str, str], StageModel] | None = None,
    usage: LLMUsage | None = None,
    escalate_read: bool = False,
) -> StructuredCall | None:
    """``llm(prompt, schema, label)``, or None when the wanted CLI is not installed.

    ``auto`` starts with the CLI that setup-claude chose (Codex without that setup) and
    tries the other one when a call fails.
    """

    from .claude_exec import ClaudeExecRuntime, resolve_claude_command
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
    found = {"codex": resolve_codex_command(codex_command), "claude": resolve_claude_command(claude_command)}
    order = [cli for cli in order if found[cli]]
    if not order:
        return None
    chosen = models or DEFAULT_STAGE_MODELS
    counter = usage or LLMUsage()
    stages = {label: stage for stage, label in STAGE_LABELS.items()}

    def runtime(cli: str, stage: str) -> CodexExecRuntime | ClaudeExecRuntime:
        choice = chosen[stage, cli]

        def count(tokens: dict[str, int]) -> None:
            counter.add(stage, f"{cli}:{choice.model or 'default'}@{choice.effort}", tokens)

        if cli == "codex":
            return CodexExecRuntime(
                codex_command=codex_command,
                project_root=project_root,
                timeout_seconds=timeout_seconds,
                model=choice.model,
                reasoning_effort=choice.effort,
                on_usage=count,
            )
        return ClaudeExecRuntime(
            claude_command=claude_command,
            project_root=project_root,
            timeout_seconds=timeout_seconds,
            model=choice.model,
            effort=choice.effort,
            on_usage=count,
        )

    def call(prompt: str, schema: dict[str, object], label: str) -> dict[str, object]:
        errors: list[str] = []
        for index, cli in enumerate(order):
            try:
                with telemetry_context(fallback=index > 0, attempt=index + 1):
                    result = runtime(cli, stages[label]).run_structured(
                        prompt=prompt, schema=schema, schema_filename="wiki-compile-schema.json", error_label=label
                    )
                if escalate_read and stages[label] == "read" and not _valid_extraction(result, prompt):
                    if chosen["read",cli] != chosen["check",cli]:
                        with telemetry_context(fallback=True, retry=True, attempt=index+2):
                            result = runtime(cli, "check").run_structured(
                                prompt=prompt, schema=schema, schema_filename="wiki-compile-schema.json", error_label=label
                            )
                    if not _valid_extraction(result, prompt):
                        raise ValueError("unverified wiki extraction")
                return result
            except BudgetExceeded:
                raise
            except Exception as exc:  # noqa: BLE001 - not logged in, usage limit, timeout: try the other CLI
                errors.append(f"{cli}: {str(exc)[:300]}")
                if escalate_read and stages[label] == "read":
                    break
        raise RuntimeError("; ".join(errors))

    return call


def _valid_extraction(result: dict, prompt: str) -> bool:
    notes = result.get("notes")
    text = " ".join(prompt.partition("CONVERSATION\n")[2].split())
    if not isinstance(notes, list):
        return False
    for note in notes:
        if not isinstance(note,dict) or not note.get("fact") or note.get("state") == "conflict":
            return False
        quote = " ".join(str(note.get("quote") or "").split())
        if not quote or quote not in text:
            return False
    return True
