from __future__ import annotations

import argparse
from collections.abc import Callable
import json
import sys
from typing import Any

from ..atom_lifecycle import (
    EVENT_KINDS,
    EVENT_STATUSES,
    compute_atom_state,
    materialize_atom_state,
    propose_atom_revision,
    review_atom_revision,
)
from ..artifact_pipeline import export_revision_promotion_candidates
from ..derived_indexes import refresh_derived_indexes
from ..paths import HarnessPaths

AddProjectRootArgument = Callable[[argparse.ArgumentParser], None]


def register_atom_revision_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: AddProjectRootArgument,
) -> None:
    parser = subparsers.add_parser(
        "atom-revisions",
        help="Propose, review and inspect reviewed corrections to claim/decision atoms",
        description=(
            "Append-only revision ledger for claim/decision atoms. Proposals never apply on their own; "
            "approvals apply in review order and stale or conflicting ones are reported, not applied."
        ),
    )
    actions = parser.add_subparsers(dest="atom_revision_action", required=True)

    propose = actions.add_parser("propose", help="Propose a revise/retract/tombstone event")
    propose.add_argument("--kind", required=True, choices=EVENT_KINDS)
    propose.add_argument("--target", required=True, help="Target content_key or atom_id")
    propose.add_argument("--new-text", default=None, help="Replacement text (revise only)")
    propose.add_argument(
        "--evidence", action="append", required=True, help="Evidence ref, e.g. codex-thread:<id>#messages=4 (repeatable)"
    )
    propose.add_argument("--event-time", required=True, help="When the correction happened in the source (ISO-8601)")
    propose.add_argument("--reason", required=True)
    propose.add_argument(
        "--base-revision", type=int, default=None, help="Revision the proposal was made against (default: current)"
    )
    add_project_root_argument(propose)

    listing = actions.add_parser("list", help="List revision events and their status")
    listing.add_argument("--status", choices=EVENT_STATUSES, default=None)
    listing.add_argument("--json", action="store_true")
    add_project_root_argument(listing)

    for name, help_text in (("approve", "Approve and apply a proposed event"), ("reject", "Reject a proposed event")):
        review = actions.add_parser(name, help=help_text)
        review.add_argument("--event-id", required=True)
        review.add_argument("--note", default="")
        if name == "approve":
            review.add_argument(
                "--allow-weak-evidence",
                action="store_true",
                help="Approve a decision revision backed only by assistant/unknown evidence",
            )
        add_project_root_argument(review)

    state = actions.add_parser("state", help="Rebuild data/atoms/state.json from atoms and the ledger")
    add_project_root_argument(state)


def handle_atom_revisions_command(*, args: Any, paths: HarnessPaths) -> int:
    action = args.atom_revision_action
    try:
        if action == "propose":
            event, created = propose_atom_revision(
                paths=paths,
                kind=args.kind,
                target=args.target,
                new_text=args.new_text,
                evidence_refs=args.evidence,
                event_time=args.event_time,
                reason=args.reason,
                base_revision=args.base_revision,
            )
            print(f"event_id={event.event_id}")
            print(f"created={'true' if created else 'false'}")
            print(f"target={event.target_key}")
            print(f"base_revision={event.base_revision}")
            print(f"source_kind={event.source_kind}")
            return 0
        if action in {"approve", "reject"}:
            status = review_atom_revision(
                paths=paths,
                event_id=args.event_id,
                decision="approved" if action == "approve" else "rejected",
                note=args.note,
                allow_weak_evidence=getattr(args, "allow_weak_evidence", False),
            )
            print(f"event_id={args.event_id}")
            print(f"status={status}")
            if status == "approved":
                revision_promotions = export_revision_promotion_candidates(paths=paths)
                if revision_promotions is not None:
                    print(f"wiki_review_candidates={revision_promotions}")
            if status in {"approved", "rejected"}:
                print(refresh_derived_indexes(paths.project_root, create=False).summary())
            if status in {"conflict", "stale"}:
                print("note=not applied; re-propose against the current revision after checking the evidence")
            return 0 if status in {"approved", "rejected"} else 2
        if action == "state":
            path, state = materialize_atom_state(paths)
            print(path)
            revision_promotions = export_revision_promotion_candidates(paths=paths)
            if revision_promotions is not None:
                print(revision_promotions)
            print(f"atoms={len(state.atoms)} events={len(state.events)}")
            return 0
    except (KeyError, ValueError) as exc:
        print(f"error: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1

    state = compute_atom_state(paths)
    rows = [
        {**event.to_record(), "status": state.event_status[event_id]}
        for event_id, event in state.events.items()
        if args.status is None or state.event_status[event_id] == args.status
    ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for row in rows:
        change = f" -> {row['new_key']}" if row["new_key"] else ""
        print(
            f"{row['event_id']} {row['status']} {row['kind']} {row['target_key']}{change} "
            f"base={row['base_revision']} source={row['source_kind']} at={row['event_time']}"
        )
    return 0
