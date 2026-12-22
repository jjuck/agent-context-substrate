"""Explicit local review timing and paired, evidence-backed human score sheets."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from ..quality_review import prepare_wiki_comparison, score_wiki_comparison
from ..wiki_review_metrics import REASONS, RETRY_OUTCOMES, record_review_event, review_report


def register_wiki_review_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Callable[[argparse.ArgumentParser], None],
) -> None:
    parser = subparsers.add_parser(
        "wiki-review", help="Report patch/compile review effort or prepare paired human scores"
    )
    add_project_root_argument(parser)
    parser.add_argument("--wiki-root", type=Path, help="Include outstanding local correction and compile evidence")
    parser.add_argument("--record", metavar="ID", help="Append an explicit local review event")
    parser.add_argument("--path-kind", choices=("patch", "compile"))
    parser.add_argument("--reason", choices=sorted(REASONS))
    parser.add_argument("--resolved", action="store_true")
    parser.add_argument("--human-edit-seconds", type=float, default=0, help="Additional human editing time")
    parser.add_argument("--retry-outcome", choices=sorted(RETRY_OUTCOMES), default="not_attempted")
    parser.add_argument("--retry-count", type=int, default=0)
    parser.add_argument("--evidence-ref", action="append", default=[])
    parser.add_argument("--prepare-before", type=Path, help="Private wiki snapshot before the change")
    parser.add_argument("--prepare-after", type=Path, help="Private wiki snapshot after the change")
    parser.add_argument("--output", type=Path, help="New private review directory outside the wikis and project")
    parser.add_argument("--seed", default="acs-35")
    parser.add_argument("--topics", type=int, default=10)
    parser.add_argument("--score", type=Path, help="Directory of completed paired human sheets")


def handle_wiki_review_command(*, args: Any) -> int:
    try:
        actions = bool(args.record) + bool(args.prepare_before or args.prepare_after) + bool(args.score)
        if actions > 1:
            raise ValueError("select only one review action")
        if args.record:
            if not args.path_kind or not args.reason:
                raise ValueError("--record requires --path-kind and --reason")
            result = record_review_event(
                args.project_root,
                item_id=args.record,
                path_kind=args.path_kind,
                reason=args.reason,
                status="resolved" if args.resolved else "waiting",
                human_edit_seconds=args.human_edit_seconds,
                retry_outcome=args.retry_outcome,
                retry_count=args.retry_count,
                evidence_refs=args.evidence_ref,
            )
        elif args.prepare_before or args.prepare_after:
            if not args.prepare_before or not args.prepare_after or not args.output:
                raise ValueError("preparing sheets requires --prepare-before, --prepare-after and --output")
            if args.output.resolve().is_relative_to(Path(args.project_root).resolve()):
                raise ValueError("choose a private output directory outside the project")
            result = prepare_wiki_comparison(
                args.prepare_before, args.prepare_after, args.output, seed=args.seed, topics=args.topics
            )
        elif args.score:
            result = score_wiki_comparison(args.score)
        else:
            result = review_report(args.project_root)
            if args.wiki_root:
                from ..paths import HarnessPaths
                from ..wiki_review import compile_review_items

                result["compile_items"] = compile_review_items(
                    HarnessPaths(project_root=args.project_root, wiki_root=args.wiki_root)
                )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"wiki review failed: {exc}")
        return 2
