"""Read-only diagnostics and explicit creation of private human review sheets."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Callable

from ..hook_trace import summarize_hook_traces
from ..quality_review import prepare_review, score_review
from ..token_telemetry import TELEMETRY_ENV, read_usage_report


def register_measurements(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    add_root: Callable[[argparse.ArgumentParser], None],
) -> None:
    trace = subparsers.add_parser("hook-traces", help="Inspect recent Stop chains and completion receipts as JSON")
    add_root(trace)
    trace.add_argument("--adapter", choices=("codex", "claude"), default="codex")
    trace.add_argument("--event-log", type=Path, help="Override the adapter's default hook log")
    trace.add_argument("--limit", type=int, default=20, help="Number of most recent non-skipped receipts")
    trace.add_argument("--trace-id", help="Show a single trace by ID")
    usage = subparsers.add_parser("token-usage", help="Report observed model calls and missing measurements as JSON")
    usage.add_argument("--path", default=os.getenv(TELEMETRY_ENV), help=f"Telemetry JSONL (default: {TELEMETRY_ENV})")

    review = subparsers.add_parser("quality-review", help="Prepare or score private summary and wiki review sheets")
    actions = review.add_subparsers(dest="action", required=True)
    prepare = actions.add_parser("prepare", help="Create a new private review directory outside the project and wiki")
    add_root(prepare)
    prepare.add_argument("--wiki-root", type=Path, required=True)
    prepare.add_argument("--seed", default="acs-0b-v1")
    prepare.add_argument("--retrieval-report", type=Path, help="Optional eval-retrieval JSON for answer review")
    prepare.add_argument("--output", type=Path, required=True)
    score = actions.add_parser("score", help="Aggregate filled-in rows without treating blanks as zero")
    score.add_argument("--directory", type=Path, required=True)


def handle_measurement(args: argparse.Namespace) -> int:
    try:
        if args.command == "hook-traces":
            if args.limit < 1:
                raise ValueError("--limit must be positive")
            report = summarize_hook_traces(args.project_root, args.adapter, event_log_path=args.event_log)
            traces = report["traces"]
            if args.trace_id:
                selected = [t for t in traces if t["trace_id"] == args.trace_id]
                if not selected:
                    raise ValueError("unknown trace ID")
            else:
                selected = [t for t in traces if t["status"] != "skipped"][-args.limit :]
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
            report = read_usage_report(args.path)
        elif args.action == "prepare":
            report = prepare_review(
                Path(args.project_root),
                args.wiki_root,
                args.output,
                seed=args.seed,
                retrieval_report=args.retrieval_report,
            )
        else:
            report = score_review(args.directory)
    except (ValueError, OSError, KeyError) as exc:
        raise SystemExit(f"{args.command}: {exc}") from exc
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0
