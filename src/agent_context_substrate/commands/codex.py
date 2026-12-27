from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import json
import os
import sqlite3
import sys

from ..llm_runtime import DEFAULT_LLM_MAX_INPUT_CHARS
from ..codex_integration import (
    run_codex_thread_finalize_pipeline,
    run_codex_watch_loop,
    run_codex_watch_once,
)
from ..codex_jobs import CodexJob, CodexJobQueue, default_codex_jobs_path
from ..codex_runtime_config import load_codex_runtime_config
from ..codex_source import (
    CodexWorkspaceMismatch,
    codex_hook_support_status,
    codex_installed_hook_status,
    discover_codex_threads,
    resolve_codex_home,
)
from ..retrieval import expand_hit, search_knowledge
from ..retrieval_graph import GraphFilter
from ..search_index import fts5_trigram_available, index_status, rebuild_search_index
from ..summarizer_backends import LLMInputSafetyOptions
from ..codex_worker import (
    CODEX_FINALIZE_LOCK_BUSY_EXIT_CODE,
    CODEX_FINALIZE_LOCK_BUSY_MARKER,
    read_codex_worker_status,
    run_codex_worker,
)
from ..process_lock import LockTimeoutError
from ..workspace_evidence import WorkspaceFilter


def default_wiki_root() -> str:
    return os.environ.get("WIKI_PATH") or str(Path.home() / "LLM Wiki")


def handle_codex_status_command(*, args: Any) -> int:
    codex_home = resolve_codex_home(getattr(args, "codex_home", None))
    threads = discover_codex_threads(codex_home=codex_home)
    plugin_root = codex_home / "plugins" / "agent-context-substrate"
    config = load_codex_runtime_config(plugin_root)
    print(f"codex_home={codex_home}")
    print(f"state_db={codex_home / 'state_5.sqlite'}")
    print(f"hook_support={codex_hook_support_status(codex_home=codex_home)}")
    print(f"hook_primary={codex_installed_hook_status(codex_home=codex_home)}")
    print("watcher_fallback=available")
    _print_codex_async_status(config)
    print(f"thread_count={len(threads)}")
    for thread in threads[:10]:
        print(
            " ".join(
                [
                    f"thread_id={thread.thread_id}",
                    f"title={thread.title or ''}",
                    f"rollout_path={thread.rollout_path}",
                ]
            )
        )
    return 0


def handle_codex_finalize_command(*, args: Any) -> int:
    if args.summary_mode == "custom-command" and not args.summarizer_command:
        raise SystemExit("--summary-mode custom-command requires --summarizer-command")
    expected_values = [args.expected_rollout_path, args.expected_rollout_mtime_ns, args.expected_rollout_size]
    if any(value is not None for value in expected_values) and not all(value is not None for value in expected_values):
        raise SystemExit("expected rollout fingerprint arguments must be provided together")
    expected_fingerprint = None
    if all(value is not None for value in expected_values):
        expected_fingerprint = {
            "thread_id": args.thread_id,
            "rollout_path": args.expected_rollout_path,
            "mtime_ns": args.expected_rollout_mtime_ns,
            "size": args.expected_rollout_size,
        }
    try:
        result = run_codex_thread_finalize_pipeline(
            thread_id=args.thread_id,
            codex_home=args.codex_home,
            project_root=args.project_root,
            wiki_root=args.wiki_root,
            task_title=args.task_title,
            unit_title=args.unit_title,
            goal=args.goal,
            related_pages=list(args.related_pages),
            max_tool_output_chars=args.max_tool_output_chars,
            summary_mode=args.summary_mode,
            summarizer_command=args.summarizer_command,
            summary_model=args.summary_model,
            summary_budget=args.summary_budget,
            summary_cache=args.summary_cache == "on",
            codex_cli_command=args.codex_cli_command,
            codex_timeout_seconds=args.codex_timeout_seconds,
            llm_safety=_llm_safety_from_args(args),
            wiki_auto_mode=args.wiki_auto_mode,
            wiki_write_judge_mode=args.wiki_write_judge_mode,
            wiki_auto_min_score=args.wiki_auto_min_score,
            expected_rollout_fingerprint=expected_fingerprint,
            expected_config_digest=args.expected_config_digest,
            runtime_plugin_root=args.runtime_plugin_root,
        )
    except CodexWorkspaceMismatch:
        print(CodexWorkspaceMismatch.marker, file=sys.stderr)
        return CodexWorkspaceMismatch.exit_code
    except LockTimeoutError as exc:
        print(f"{CODEX_FINALIZE_LOCK_BUSY_MARKER}: {exc}", file=sys.stderr)
        return CODEX_FINALIZE_LOCK_BUSY_EXIT_CODE
    print(f"raw_export_path={result.raw_export_path}")
    print(f"packet_json_path={result.packet_json_path}")
    print(f"packet_markdown_path={result.packet_markdown_path}")
    print(f"recovery_json_path={result.recovery_json_path}")
    if result.summary_micro_path is not None:
        print(f"summary_micro_path={result.summary_micro_path}")
    if result.summary_unit_path is not None:
        print(f"summary_unit_path={result.summary_unit_path}")
    if result.summary_evidence_path is not None:
        print(f"summary_evidence_path={result.summary_evidence_path}")
    if result.wiki_decision_path is not None:
        print(f"wiki_decision_path={result.wiki_decision_path}")
    if result.wiki_patch_path is not None:
        print(f"wiki_patch_path={result.wiki_patch_path}")
    if result.wiki_patch_markdown_path is not None:
        print(f"wiki_patch_markdown_path={result.wiki_patch_markdown_path}")
    if result.wiki_apply_result is not None:
        print(f"wiki_apply_dry_run={result.wiki_apply_result.dry_run}")
        print(f"wiki_apply_applied_count={len(result.wiki_apply_result.applied_patch_ids)}")
    print(f"lint_issue_count={result.lint_issue_count}")
    return 0


def handle_codex_worker_command(*, args: Any) -> int:
    result = run_codex_worker(
        plugin_root=args.plugin_root,
        worker_id=args.worker_id,
        max_jobs=args.max_jobs,
    )
    print(f"worker_lock_acquired={str(result.lock_acquired).lower()}")
    print(f"claimed_count={result.claimed_count}")
    print(f"completed_count={result.completed_count}")
    print(f"retried_count={result.retried_count}")
    print(f"dead_letter_count={result.dead_letter_count}")
    print(f"refreshed_count={result.refreshed_count}")
    return 0


def handle_codex_jobs_command(*, args: Any) -> int:
    codex_home = resolve_codex_home(getattr(args, "codex_home", None))
    plugin_root = codex_home / "plugins" / "agent-context-substrate"
    config = load_codex_runtime_config(plugin_root)
    project_root_value = str(config.get("project_root") or "").strip()
    if not project_root_value:
        print("codex_jobs_error=installed config has no project_root")
        return 1
    queue_path = default_codex_jobs_path(Path(project_root_value).expanduser().resolve(strict=False))
    if not queue_path.exists():
        if args.jobs_action == "list":
            print("job_count=0")
            return 0
        print(f"codex_jobs_error=queue is not initialized: {queue_path}")
        return 1
    try:
        queue = CodexJobQueue(queue_path)
        if args.jobs_action == "retry":
            requeued = queue.requeue_dead_letter(args.job_id)
            print(f"job_id={args.job_id}")
            print(f"requeued={str(requeued).lower()}")
            if requeued:
                print(f"next_command=agent-context-substrate codex-worker --plugin-root {plugin_root}")
            return 0 if requeued else 1
        jobs = queue.list_jobs(status=args.status, limit=args.limit)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"codex_jobs_error={type(exc).__name__}: {exc}")
        return 1
    if args.json:
        print(json.dumps([_codex_job_view(job) for job in jobs], ensure_ascii=False, indent=2))
    else:
        print(f"job_count={len(jobs)}")
        for job in jobs:
            print(
                " ".join(
                    [
                        f"job_id={job.id}",
                        f"thread_id={job.thread_id}",
                        f"status={job.status}",
                        f"attempts={job.attempt_count}",
                        f"last_error={job.last_error}",
                    ]
                )
            )
    return 0


def handle_codex_watch_command(*, args: Any) -> int:
    if args.summary_mode == "custom-command" and not args.summarizer_command:
        raise SystemExit("--summary-mode custom-command requires --summarizer-command")
    if args.once:
        result = run_codex_watch_once(
            codex_home=args.codex_home,
            project_root=args.project_root,
            wiki_root=args.wiki_root,
            idle_seconds=args.idle_seconds,
            state_path=args.state_path,
            max_tool_output_chars=args.max_tool_output_chars,
            summary_mode=args.summary_mode,
            summarizer_command=args.summarizer_command,
            summary_model=args.summary_model,
            summary_budget=args.summary_budget,
            summary_cache=args.summary_cache == "on",
            codex_cli_command=args.codex_cli_command,
            codex_timeout_seconds=args.codex_timeout_seconds,
            llm_safety=_llm_safety_from_args(args),
            wiki_auto_mode=args.wiki_auto_mode,
            wiki_write_judge_mode=args.wiki_write_judge_mode,
            wiki_auto_min_score=args.wiki_auto_min_score,
        )
        print(f"processed={len(result.processed_thread_ids)}")
        for thread_id in result.processed_thread_ids:
            print(f"thread_id={thread_id}")
        return 0
    try:
        run_codex_watch_loop(
            codex_home=args.codex_home,
            project_root=args.project_root,
            wiki_root=args.wiki_root,
            interval_seconds=args.interval_seconds,
            idle_seconds=args.idle_seconds,
            state_path=args.state_path,
            max_tool_output_chars=args.max_tool_output_chars,
            summary_mode=args.summary_mode,
            summarizer_command=args.summarizer_command,
            summary_model=args.summary_model,
            summary_budget=args.summary_budget,
            summary_cache=args.summary_cache == "on",
            codex_cli_command=args.codex_cli_command,
            codex_timeout_seconds=args.codex_timeout_seconds,
            llm_safety=_llm_safety_from_args(args),
            wiki_auto_mode=args.wiki_auto_mode,
            wiki_write_judge_mode=args.wiki_write_judge_mode,
            wiki_auto_min_score=args.wiki_auto_min_score,
        )
    except KeyboardInterrupt:
        print("codex-watch stopped")
    return 0


def _llm_safety_from_args(args: Any) -> LLMInputSafetyOptions:
    return LLMInputSafetyOptions(
        redact=getattr(args, "llm_redact", "on") == "on",
        max_input_chars=getattr(args, "llm_max_input_chars", DEFAULT_LLM_MAX_INPUT_CHARS),
        allow_code_snippets=getattr(args, "llm_allow_code_snippets", "off") == "on",
        path_policy=getattr(args, "llm_path_policy", "redact"),
    )


def _codex_job_view(job: CodexJob) -> dict[str, Any]:
    return {
        "job_id": job.id,
        "thread_id": job.thread_id,
        "status": job.status,
        "attempt_count": job.attempt_count,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "available_at": job.available_at,
        "last_error": job.last_error,
        "payload": job.payload,
    }


def _print_codex_async_status(config: dict[str, Any]) -> None:
    trigger_strategy = str(config.get("trigger_strategy") or "unknown")
    print(f"trigger_strategy={trigger_strategy}")
    project_root_value = str(config.get("project_root") or "").strip()
    if not project_root_value:
        print("job_queue_path=")
        print("queue_status=not-configured")
        print("worker_status=not-configured")
        return
    project_root = Path(project_root_value).expanduser().resolve(strict=False)
    queue_path = default_codex_jobs_path(project_root)
    print(f"job_queue_path={queue_path}")
    if queue_path.exists():
        try:
            health = CodexJobQueue(queue_path).health()
        except (OSError, sqlite3.Error) as exc:
            print("queue_status=error")
            print(f"queue_error={type(exc).__name__}: {exc}")
        else:
            print("queue_status=ready")
            print(f"queue_pending_count={health.pending_count}")
            print(f"queue_queued_count={health.queued_count}")
            print(f"queue_leased_count={health.leased_count}")
            print(f"queue_retry_count={health.retry_count}")
            print(f"queue_dead_letter_count={health.dead_letter_count}")
            oldest = "" if health.oldest_pending_age_seconds is None else f"{health.oldest_pending_age_seconds:.1f}"
            print(f"queue_oldest_pending_age_seconds={oldest}")
    else:
        print("queue_status=not-initialized")
        print("queue_pending_count=0")
        print("queue_queued_count=0")
        print("queue_leased_count=0")
        print("queue_retry_count=0")
        print("queue_dead_letter_count=0")
        print("queue_oldest_pending_age_seconds=")
    worker = read_codex_worker_status(project_root)
    print(f"worker_status={worker.get('status') or 'not-started'}")
    print(f"worker_heartbeat_age_seconds={_heartbeat_age_seconds(worker.get('heartbeat_at'))}")
    print(f"worker_last_error={worker.get('last_error') or ''}")


def _heartbeat_age_seconds(value: object) -> str:
    try:
        timestamp = datetime.fromisoformat(str(value))
    except ValueError:
        return ""
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return f"{max(0.0, (datetime.now(timezone.utc) - timestamp).total_seconds()):.1f}"


def handle_search_knowledge_command(*, args: Any) -> int:
    from ..query_expansion import exact_match, expander_from_args, search_with_expansions
    from ..context_budget import fit_hits, PROFILES

    project = getattr(args, "memory_project", None)
    workspace = getattr(args, "workspace", None)
    if workspace is not None:
        try:
            WorkspaceFilter(workspace)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        if (
            args.mode not in {"knowledge", "conversation"}
            or args.include_raw
            or project is not None
            or getattr(args, "rollout_project", None) is not None
            or getattr(args, "expand", "off") != "off"
            or getattr(args, "expansions_file", None) is not None
        ):
            raise SystemExit(
                "--workspace requires knowledge or conversation mode without --include-raw, "
                "--memory-project, --rollout-project or query expansion"
            )
    per_session = getattr(args, "per_session", None)
    if per_session is not None and (per_session < 1 or args.mode != "conversation"):
        raise SystemExit("--per-session requires --mode conversation and a positive number")
    stage = getattr(args, "memory_stage", None)
    chars = getattr(args, "context_chars", None)
    tokens = getattr(args, "context_tokens", None)
    if (stage or chars is not None or tokens is not None) and not project:
        raise SystemExit("scoped search options require --memory-project")
    if project and (args.mode != "knowledge" or args.include_raw or args.include_history
                    or args.expand != "off" or (chars is not None and chars < 1)
                    or (tokens is not None and tokens < 1)):
        raise SystemExit("scoped search requires knowledge mode, no expansion/history/raw and a positive budget")
    options = dict(
        project_root=Path(args.project_root).expanduser(),
        wiki_root=Path(args.wiki_root).expanduser(),
        limit=args.limit,
        include_raw=args.include_raw,
        mode=args.mode,
        per_session=per_session,
        memory_project=project,
        memory_stage=stage or "episodes",
        context_chars=chars if chars is not None else 12000,
        context_tokens=tokens,
        graph_depth=args.graph_depth,
        include_history=getattr(args, "include_history", False),
        as_of=getattr(args, "as_of", None),
        backend=getattr(args, "backend", "auto"),
        graph_filter=GraphFilter(
            edge_types=frozenset(args.edge_type) if getattr(args, "edge_type", None) else None,
            direction=getattr(args, "direction", "both"),
            include_history=getattr(args, "include_history", False),
            hub_limit=getattr(args, "hub_limit", 50),
            budget=getattr(args, "graph_budget", 200),
        ),
    )
    expansions = []
    if workspace is not None:
        try:
            hits = search_knowledge(args.query, workspace=workspace, **options)
        except (OSError, ValueError, sqlite3.Error):
            raise SystemExit("Workspace search unavailable. Check the options and local evidence.") from None
    elif getattr(args, "rollout_project", None) is not None:
        from ..migration_route import routed_search

        if (project or args.mode != "knowledge" or args.include_raw or args.include_history or args.as_of
                or args.expand != "off" or args.expansions_file or args.backend != "auto"
                or args.edge_type or args.direction != "both" or args.graph_depth):
            raise SystemExit("--rollout-project requires current knowledge search with default routing options")
        try:
            hits = routed_search(args.query, options["project_root"], options["wiki_root"], args.rollout_project, args.limit)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SystemExit("Project route unavailable. Check migration status and live evidence.") from exc
    elif getattr(args, "expand", "off") != "off" and not getattr(args, "expansions_file", None):
        hits = search_knowledge(args.query, **options)
        if hits and not exact_match(args.query, hits):
            expander = expander_from_args(args, project_root=options["project_root"])
            expansions = expander(args.query) if expander else []
            if expansions:
                hits = search_with_expansions(args.query, expansions=expansions, search=search_knowledge, **options)
    else:
        expander = expander_from_args(args, project_root=options["project_root"])
        expansions = expander(args.query) if expander else []
        hits = search_with_expansions(args.query, expansions=expansions, search=search_knowledge, **options)
    profile = getattr(args,"context_profile",None) or os.getenv("ACS_CONTEXT_PROFILE")
    if profile in PROFILES:
        hits = fit_hits(hits, profile)
    if args.json:
        print(json.dumps([hit.to_dict() for hit in hits], ensure_ascii=False, indent=2))
        return 0
    if expansions:
        print("expanded=" + " | ".join(expansions))
    for hit in hits:
        print(
            " ".join(
                [
                    f"hit_id={hit.hit_id}",
                    f"source={hit.source_type}",
                    f"score={hit.score:.3f}",
                    f"title={hit.title}",
                ]
            )
        )
        print(hit.snippet)
        if hit.provenance:
            print("provenance=" + ", ".join(hit.provenance))
    return 0


def handle_rebuild_search_index_command(*, args: Any) -> int:
    project_root = Path(args.project_root).expanduser()
    wiki_root = Path(args.wiki_root).expanduser()
    if args.status:
        print(f"status={index_status(project_root, wiki_root)}")
        return 0
    if not fts5_trigram_available():
        print("error=sqlite build lacks FTS5 trigram tokenizer; search stays lexical")
        return 1
    stats = rebuild_search_index(project_root, wiki_root)
    print(f"index={stats.path}")
    print(f"documents={stats.documents}")
    return 0


def handle_expand_hit_command(*, args: Any) -> int:
    workspace = getattr(args, "workspace", None)
    options = {}
    if workspace is not None:
        try:
            WorkspaceFilter(workspace)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        if getattr(args, "memory_project", None) is not None:
            raise SystemExit("--workspace cannot be combined with --memory-project")
        options["workspace"] = workspace
    try:
        detail = expand_hit(
            args.hit_id,
            project_root=Path(args.project_root).expanduser(),
            wiki_root=Path(args.wiki_root).expanduser(),
            memory_project=getattr(args, "memory_project", None),
            as_of=getattr(args, "as_of", None),
            revision=getattr(args, "revision", None),
            include_history=getattr(args, "include_history", False),
            **options,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        if workspace is not None:
            raise SystemExit("Hit unavailable in the requested workspace. Search again with --workspace.") from None
        if not isinstance(exc, ValueError):
            raise
        raise SystemExit(str(exc)) from exc
    if args.json:
        print(json.dumps(detail.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(detail.content or detail.metadata.get("status", ""))
    return 0
