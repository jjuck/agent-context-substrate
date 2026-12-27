"""Read-only diagnostics and explicit creation of private human review sheets."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Callable

from ..hook_trace import summarize_hook_traces
from ..quality_review import SUMMARY_MINIMUM, WIKI_MINIMUM, prepare_review, score_review
from ..task_review import prepare_tasks, score_tasks
from ..token_telemetry import TELEMETRY_ENV, read_usage_report


def register_measurements(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    add_root: Callable[[argparse.ArgumentParser], None],
) -> None:
    trace = subparsers.add_parser("hook-traces", help="Inspect recent Stop chains and completion receipts as JSON")
    add_root(trace)
    trace.add_argument("--adapter", choices=("codex", "claude"), default="codex")
    trace.add_argument("--event-log", type=Path, help="Override the adapter's default hook log")
    trace.add_argument("--limit", type=int, help="Number of most recent non-skipped receipts (default: 20)")
    trace.add_argument("--trace-id", help="Show a single trace by ID")
    trace.add_argument("--expected-stops", type=Path, help="Audit an ordered Codex Stop CSV with aggregate-only output")
    usage = subparsers.add_parser("token-usage", help="Report observed model calls and missing measurements as JSON")
    usage.add_argument("--path", default=os.getenv(TELEMETRY_ENV), help=f"Telemetry JSONL (default: {TELEMETRY_ENV})")
    usage.add_argument("--baseline", type=Path, help="Compare with another telemetry JSONL from the same reviewed tasks")
    usage.add_argument("--rates",type=Path,help="Confirmed per-million input, cached and output rates by provider/model")
    quality = subparsers.add_parser("token-quality", help="Record one reviewed task in the active telemetry log")
    quality.add_argument("--task-id", required=True)
    quality.add_argument("--quality-version", required=True)
    quality.add_argument("--cohort", default="default")
    quality.add_argument("--verdict", required=True, choices=("pass", "fail"))

    review = subparsers.add_parser(
        "quality-review", help="Prepare or score private summary, wiki, answer, and interface task reviews"
    )
    actions = review.add_subparsers(dest="action", required=True)
    prepare = actions.add_parser("prepare", help="Create a new private review directory outside the project and wiki")
    add_root(prepare)
    prepare.add_argument("--wiki-root", type=Path, help="Wiki directory, required when --topics is greater than zero")
    prepare.add_argument("--sessions", type=int, default=SUMMARY_MINIMUM, help="Number of sessions; 0 skips summary review")
    prepare.add_argument("--topics", type=int, default=WIKI_MINIMUM, help="Number of wiki topics; 0 skips wiki review")
    prepare.add_argument("--seed", default="acs-0b-v1")
    prepare.add_argument(
        "--retrieval-report", type=Path, help="Optional eval-retrieval JSON to match separately generated answers to queries"
    )
    prepare.add_argument("--output", type=Path, required=True)
    score = actions.add_parser("score", help="Score supplied ratings and report thresholds for the reviewed samples")
    score.add_argument("--directory", type=Path, required=True)
    score.add_argument("--project-root", type=Path, help="Revalidate sampled summary and raw exports under this ACS root")
    score.add_argument("--wiki-root", type=Path, help="Revalidate sampled pages under this wiki root")
    score.add_argument("--retrieval-report", type=Path, help="Revalidate the original retrieval report and answer labels")
    prepare_comparison = actions.add_parser("prepare-tasks", help="Create a private CLI+Obsidian and UI comparison sheet")
    add_root(prepare_comparison)
    prepare_comparison.add_argument("--output", type=Path, required=True)
    score_comparison = actions.add_parser("score-tasks", help="Score a filled-in CLI+Obsidian and UI comparison sheet")
    add_root(score_comparison)
    score_comparison.add_argument("--directory", type=Path, required=True)


def handle_measurement(args: argparse.Namespace) -> int:
    try:
        if args.command == "hook-traces" and args.expected_stops is not None:
            from ..hook_audit import audit_expected_stops

            if args.adapter != "codex" or args.trace_id is not None or args.limit is not None:
                raise ValueError("--expected-stops is Codex-only and cannot be combined with --trace-id or --limit")
            report = audit_expected_stops(args.project_root, args.expected_stops, event_log_path=args.event_log)
        elif args.command == "hook-traces":
            limit = 20 if args.limit is None else args.limit
            if limit < 1:
                raise ValueError("--limit must be positive")
            report = summarize_hook_traces(args.project_root, args.adapter, event_log_path=args.event_log)
            traces = report["traces"]
            if args.trace_id:
                selected = [t for t in traces if t["trace_id"] == args.trace_id]
                if not selected:
                    raise ValueError("unknown trace ID")
            else:
                selected = [t for t in traces if t["status"] != "skipped"][-limit:]
            report["traces"] = selected
            report["window"] = {
                "receipts": len(selected),
                "completed_with_artifacts": sum(bool(t["completed"] and t["artifacts"]) for t in selected),
                "superseded_with_artifacts": sum(
                    bool(t["completed"] and t["superseded"] and t["artifacts"]) for t in selected
                ),
            }
        elif args.command == "token-usage":
            if not args.path or not Path(args.path).expanduser().is_file():
                raise ValueError(f"specify an existing --path or set {TELEMETRY_ENV} to a telemetry file")
            if args.baseline and not args.baseline.is_file():
                raise ValueError("missing baseline telemetry file")
            rates = json.loads(args.rates.read_text(encoding="utf-8-sig")) if args.rates else None
            report = read_usage_report(args.path, baseline_path=args.baseline, rates=rates)
        elif args.command == "token-quality":
            from ..token_telemetry import record_quality_result
            if not os.getenv(TELEMETRY_ENV):
                raise ValueError(f"set {TELEMETRY_ENV} before recording a verdict")
            record_quality_result(task_id=args.task_id, quality_version=args.quality_version,
                                  passed=args.verdict=="pass", cohort=args.cohort)
            report = {"verdict":args.verdict,"quality_version":args.quality_version}
        elif args.action == "prepare":
            report = prepare_review(
                Path(args.project_root),
                args.wiki_root,
                args.output,
                seed=args.seed,
                sessions=args.sessions,
                topics=args.topics,
                retrieval_report=args.retrieval_report,
            )
        elif args.action == "prepare-tasks":
            report = prepare_tasks(Path(args.project_root), args.output)
        elif args.action == "score-tasks":
            report = score_tasks(Path(args.project_root), args.directory)
        else:
            report = score_review(
                args.directory, project_root=args.project_root, wiki_root=args.wiki_root, retrieval_report=args.retrieval_report,
            )
    except (ValueError, OSError, KeyError) as exc:
        raise SystemExit(f"{args.command}: {exc}") from exc
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0
