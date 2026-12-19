from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable

from ..llm_runtime import DEFAULT_LLM_MAX_INPUT_CHARS
from ..packet_builder import PacketBuildOptions, PacketBuildResult
from ..raw_extract import build_typed_session_bundle
from ..safe_paths import safe_artifact_stem
from ..summarizer_backends import AgentLLMRouter, LLMInputSafetyOptions
from ..summary_pipeline import SummaryOptions, build_v2_summary_artifacts


BuildPacketCallback = Callable[..., PacketBuildResult]
SummaryExportPaths = tuple[Any, Any, Any] | tuple[Any, Any, Any, Any | None]
ExportV2Callback = Callable[..., tuple[Any, ...]]
RoutingHintsCallback = Callable[..., dict[str, object]]
LLMSafetyOptionsCallback = Callable[..., object]


def build_summary_routing_hints(
    *,
    summary_model: str | None,
    summary_budget: str | None,
    codex_cli_command: str | None = None,
    codex_project_root: Path | str | None = None,
    codex_timeout_seconds: int | None = None,
) -> dict[str, object]:
    hints: dict[str, object] = {}
    if summary_model:
        hints["model"] = summary_model
    if summary_budget:
        hints["budget"] = summary_budget
    if codex_cli_command:
        hints["codex_cli_command"] = codex_cli_command
    if codex_project_root is not None:
        hints["codex_project_root"] = str(codex_project_root)
    if codex_timeout_seconds is not None:
        hints["codex_timeout_seconds"] = codex_timeout_seconds
    return hints


def build_llm_safety_options(
    *,
    llm_redact: str,
    llm_max_input_chars: int,
    llm_allow_code_snippets: str,
    llm_path_policy: str = "redact",
) -> LLMInputSafetyOptions:
    return LLMInputSafetyOptions(
        redact=llm_redact == "on",
        max_input_chars=llm_max_input_chars,
        allow_code_snippets=llm_allow_code_snippets == "on",
        path_policy=llm_path_policy,
    )


def export_v2_summary_artifacts(
    *,
    session_id: str,
    packet_id: str,
    unit_title: str,
    goal: str,
    related_pages: list[str],
    summary_mode: str,
    summarizer_command: str | None,
    paths: Any,
    agent_llm_router: AgentLLMRouter | None = None,
    routing_hints: dict[str, object] | None = None,
    summary_cache: bool = False,
    llm_safety: LLMInputSafetyOptions | None = None,
    summary_judge_mode: str = "off",
) -> tuple[Path, Path, Path]:
    session_bundle = build_typed_session_bundle(session_id=session_id, paths=paths)
    result = build_v2_summary_artifacts(
        session_bundle=session_bundle,
        paths=paths,
        options=SummaryOptions(
            session_id=session_id,
            packet_id=packet_id,
            unit_title=unit_title,
            goal=goal,
            related_pages=list(related_pages),
            summary_mode=summary_mode,
            summarizer_command=summarizer_command,
            routing_hints=dict(routing_hints or {}),
            summary_cache=summary_cache,
            agent_llm_router=agent_llm_router,
            llm_safety=llm_safety or LLMInputSafetyOptions(),
            summary_judge_mode=summary_judge_mode,
        ),
    )
    return result.as_tuple()


def handle_build_context_packet_command(
    *,
    args: Any,
    parser: Any,
    paths: Any,
    build_packet_from_session: BuildPacketCallback,
    export_v2_summary_artifacts: ExportV2Callback,
    summary_routing_hints: RoutingHintsCallback,
    llm_safety_options: LLMSafetyOptionsCallback | None = None,
) -> int:
    """Handle the build-context-packet CLI command.

    The heavy packet/summary pipeline is injected as callbacks for now so this
    command handler can be split out without changing packet-only behavior.
    """

    summary_judge_mode = getattr(args, "summary_judge_mode", "off") or "off"
    if summary_judge_mode != "off" and not args.summary_mode:
        parser.error("--summary-judge-mode requires --summary-mode so there are summary artifacts to evaluate")
    if args.summary_mode == "custom-command" and not args.summarizer_command:
        parser.error("--summary-mode custom-command requires --summarizer-command")
    if args.summary_mode in {"agent-llm", "hybrid"}:
        parser.error("--summary-mode agent-llm/hybrid requires host Agent integration with an injected Agent LLM router")

    result = build_packet_from_session(
        paths=paths,
        options=PacketBuildOptions(
            session_id=args.session_id,
            packet_id=args.packet_id,
            task_title=args.task_title,
            macro_context=args.macro_context,
            unit_title=args.unit_title,
            goal=args.goal,
            related_pages=list(args.related_pages),
        ),
    )
    packet = result.packet
    print(result.raw_export_path)
    print(result.packet_json_path)
    print(result.packet_markdown_path)
    if args.summary_mode:
        summary_paths = export_v2_summary_artifacts(
            session_id=args.session_id,
            packet_id=args.packet_id,
            unit_title=args.unit_title,
            goal=args.goal,
            related_pages=list(args.related_pages),
            summary_mode=args.summary_mode,
            summarizer_command=args.summarizer_command,
            paths=paths,
            routing_hints=summary_routing_hints(
                summary_model=args.summary_model,
                summary_budget=args.summary_budget,
                codex_cli_command=(
                    getattr(args, "codex_cli_command", None)
                    if args.summary_mode in {"codex-cli", "auto"}
                    else None
                ),
                codex_project_root=paths.project_root if args.summary_mode in {"codex-cli", "auto"} else None,
                codex_timeout_seconds=(
                    getattr(args, "codex_timeout_seconds", None)
                    if args.summary_mode in {"codex-cli", "auto"}
                    else None
                ),
            ),
            summary_cache=args.summary_cache == "on",
            summary_judge_mode=getattr(args, "summary_judge_mode", "off"),
            llm_safety=(
                llm_safety_options(
                    llm_redact=getattr(args, "llm_redact", "on"),
                    llm_max_input_chars=getattr(args, "llm_max_input_chars", DEFAULT_LLM_MAX_INPUT_CHARS),
                    llm_allow_code_snippets=getattr(args, "llm_allow_code_snippets", "off"),
                    llm_path_policy=getattr(args, "llm_path_policy", "redact"),
                )
                if llm_safety_options is not None
                else None
            ),
        )
        micro_v2_path, unit_v2_path, evidence_path, judge_path = _unpack_v2_summary_paths(summary_paths)
        judge_path = _summary_judge_path_if_exported(
            paths=paths,
            packet_id=args.packet_id,
            summary_judge_mode=summary_judge_mode,
            candidate=judge_path,
        )
        print(micro_v2_path)
        print(unit_v2_path)
        print(evidence_path)
        if judge_path is not None:
            print(judge_path)
        _warn_for_summary_fallbacks(micro_v2_path, unit_v2_path)
    print(
        " ".join(
            [
                f"micro_summaries={len(packet.micro_summaries)}",
                f"unit_summaries={len(packet.unit_summaries)}",
                f"critical_files={len(packet.critical_files)}",
            ]
        )
    )
    return 0


def _unpack_v2_summary_paths(summary_paths: tuple[Any, ...]) -> tuple[Any, Any, Any, Any | None]:
    if len(summary_paths) == 3:
        micro_path, unit_path, evidence_path = summary_paths
        return micro_path, unit_path, evidence_path, None
    if len(summary_paths) == 4:
        micro_path, unit_path, evidence_path, judge_path = summary_paths
        return micro_path, unit_path, evidence_path, judge_path
    raise ValueError(f"v2 summary export returned {len(summary_paths)} paths; expected 3 or 4")


def _summary_judge_path_if_exported(
    *,
    paths: Any,
    packet_id: str,
    summary_judge_mode: str,
    candidate: Any | None = None,
) -> Path | None:
    if summary_judge_mode == "off":
        return None
    if candidate is not None:
        candidate_path = Path(candidate)
        if candidate_path.exists():
            return candidate_path
    safe_packet_id = safe_artifact_stem(packet_id, label="packet id")
    judge_path = Path(paths.exports_dir) / "evals" / f"{safe_packet_id}-summary-judge.json"
    return judge_path if judge_path.exists() else None


def _warn_for_summary_fallbacks(*summary_paths: Path) -> None:
    """Print a concise CLI warning when a v2 summary used fallback behavior."""

    for summary_path in summary_paths:
        warning = _summary_fallback_warning(summary_path)
        if warning:
            print(warning, file=sys.stderr)


def _summary_fallback_warning(summary_path: Path) -> str | None:
    try:
        payload = json.loads(Path(summary_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    metadata = payload.get("metadata") if isinstance(payload, dict) else None
    if not isinstance(metadata, dict):
        return None
    fallback_from = metadata.get("fallback_from")
    fallback_reason = metadata.get("fallback_reason")
    if not fallback_from:
        return None
    reason = f" reason={fallback_reason}" if fallback_reason else ""
    return f"WARNING: summary fallback in {Path(summary_path).name}: from={fallback_from}{reason}"
