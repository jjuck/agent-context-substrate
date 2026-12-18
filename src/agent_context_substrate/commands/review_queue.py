from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from ..paths import HarnessPaths
from ..review_queue import (
    ReviewPlan,
    apply_review_plan,
    load_queue,
    plan_duplicates,
    render_queue_markdown,
    select_items,
    summarize_queue,
)


_BATCH_ACTIONS = {"accept": "accepted", "reject": "rejected"}
_PREVIEW_LIMIT = 20


def register_review_queue_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Callable[[argparse.ArgumentParser], None],
) -> None:
    parser = subparsers.add_parser(
        "review-queue",
        help="Overview and batch review of pending promotion candidates",
        description=(
            "Show the promotion review backlog grouped by page, packet or kind, and accept, reject, expire "
            "or de-duplicate pending candidates in batches. Writing actions only preview unless --yes is given."
        ),
    )
    actions = parser.add_subparsers(dest="review_queue_action", required=True)

    show = actions.add_parser("show", help="Summarize the backlog (read-only)")
    add_project_root_argument(show)
    show.add_argument("--group-by", choices=["target", "packet", "kind"], default="target")
    show.add_argument("--limit", type=int, default=20, help="Groups to list (default 20)")
    show.add_argument("--json", action="store_true", help="Print the summary as JSON")

    for name, help_text in (
        ("accept", "Accept the pending candidates that match the filters"),
        ("reject", "Reject the pending candidates that match the filters"),
    ):
        batch = actions.add_parser(name, help=help_text)
        add_project_root_argument(batch)
        _add_filters(batch)
        _add_write_options(batch)

    expire = actions.add_parser("expire", help="Mark pending candidates older than N days as expired")
    add_project_root_argument(expire)
    expire.add_argument("--older-than-days", type=float, required=True, help="Age limit in days")
    _add_filters(expire, include_age=False)
    _add_write_options(expire)

    dedupe = actions.add_parser(
        "dedupe",
        help="Mark pending candidates that repeat a claim for the same page as duplicate",
    )
    add_project_root_argument(dedupe)
    _add_write_options(dedupe)


def handle_review_queue_command(*, args: Any) -> int:
    paths = HarnessPaths(project_root=Path(args.project_root).resolve())
    items = load_queue(paths)
    action = args.review_queue_action
    if action == "show":
        group_by = {"target": "target_page"}.get(args.group_by, args.group_by)
        summary = summarize_queue(items, group_by=group_by, limit=max(args.limit, 1))
        print(json.dumps(summary, ensure_ascii=False, indent=2) if args.json else render_queue_markdown(summary))
        return 0

    if action == "dedupe":
        plan = plan_duplicates(items)
    else:
        if action in _BATCH_ACTIONS and not _has_filter(args):
            print("Give at least one filter (--candidate-id, --target-page, --packet-id, --kind, --older-than-days or --max-confidence).")
            return 2
        selected = select_items(
            items,
            candidate_ids=args.candidate_id or (),
            target_pages=args.target_page or (),
            packet_ids=args.packet_id or (),
            kinds=args.kind or (),
            older_than_days=args.older_than_days,
            max_confidence=args.max_confidence,
        )
        status = _BATCH_ACTIONS.get(action, "expired")
        plan = ReviewPlan()
        for item in selected:
            plan.add(item, status)

    by_id = {item.candidate_id: item for item in items}
    preview = [
        {
            "candidate_id": candidate_id,
            "new_status": status,
            "target_page": by_id[candidate_id].target_page,
            "proposed_change": by_id[candidate_id].proposed_change[:120],
            **extra,
        }
        for candidate_id, (status, extra) in list(plan.changes.items())[:_PREVIEW_LIMIT]
    ]
    written: dict[str, int] = {}
    if args.yes:
        written = apply_review_plan(paths, plan, reviewer=args.reviewer, note=args.note)
    result = {
        "action": action,
        "matched": len(plan.changes),
        "written": written,
        "dry_run": not args.yes,
        "preview": preview,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        verb = "updated" if args.yes else "would update"
        print(f"{action}: {verb} {len(plan.changes)} pending candidate(s)")
        for row in preview:
            extra = f" (duplicate of {row['duplicate_of']})" if row.get("duplicate_of") else ""
            print(f"- {row['candidate_id']} -> {row['new_status']}{extra}: [{row['target_page']}] {row['proposed_change']}")
        if len(plan.changes) > len(preview):
            print(f"- ... and {len(plan.changes) - len(preview)} more")
        if not args.yes and plan.changes:
            print("Preview only. Re-run with --yes to write.")
    return 0


def _add_filters(parser: argparse.ArgumentParser, *, include_age: bool = True) -> None:
    parser.add_argument("--candidate-id", action="append", help="Candidate id; repeat for several")
    parser.add_argument("--target-page", action="append", help="Target page (case-insensitive); repeatable")
    parser.add_argument("--packet-id", action="append", help="Packet id; repeatable")
    parser.add_argument("--kind", action="append", help="Candidate kind; repeatable")
    if include_age:
        parser.add_argument("--older-than-days", type=float, help="Only candidates queued longer ago")
    parser.add_argument("--max-confidence", type=float, help="Only candidates at or below this confidence")


def _add_write_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--yes", action="store_true", help="Write the changes (default: preview only)")
    parser.add_argument("--reviewer", help="Reviewer identity to record")
    parser.add_argument("--note", help="Review note to record")
    parser.add_argument("--json", action="store_true", help="Print the result as JSON")


def _has_filter(args: Any) -> bool:
    return any(
        [
            args.candidate_id,
            args.target_page,
            args.packet_id,
            args.kind,
            args.older_than_days is not None,
            args.max_confidence is not None,
        ]
    )
