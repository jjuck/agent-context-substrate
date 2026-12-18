from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from ..health import collect_health, render_health_markdown
from ..ledger import SessionLedger
from ..paths import HarnessPaths
from ..recovery import build_recovery_brief


def register_health_commands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Callable[[argparse.ArgumentParser], None],
) -> None:
    health = subparsers.add_parser(
        "health",
        help="Report recovery quality, review backlog, job and storage metrics (read-only)",
        description=(
            "Summarize the generated artifacts under <project_root>/data: recovery-brief quality, summary "
            "backends, promotion and wiki-patch backlog, write-judge outcomes, durable jobs and export size, "
            "and compare them with the default targets."
        ),
    )
    add_project_root_argument(health)
    health.add_argument("--json", action="store_true", help="Print the full report as JSON")
    health.add_argument("--fail-on-warn", action="store_true", help="Exit 1 when any target is not met")

    rebuild = subparsers.add_parser(
        "rebuild-recovery-briefs",
        help="Rebuild recovery briefs for finalized sessions from their current packets and summaries",
        description=(
            "Re-derive data/exports/recovery/<session>.json for finalized sessions, for example after the "
            "recovery brief learned to read structured unit summaries. Use --dry-run to only compare."
        ),
    )
    add_project_root_argument(rebuild)
    rebuild.add_argument("--wiki-root", help="Wiki root (defaults to WIKI_PATH or ~/wiki)")
    rebuild.add_argument(
        "--session-id",
        action="append",
        default=None,
        help="Rebuild only this session (repeatable); default is every finalized session",
    )
    rebuild.add_argument("--dry-run", action="store_true", help="Compute the new briefs without writing them")
    rebuild.add_argument("--json", action="store_true", help="Print the result as JSON")


def handle_health_command(*, args: Any) -> int:
    report = collect_health(Path(args.project_root).resolve())
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_health_markdown(report))
    if args.fail_on_warn and any(target["status"] == "warn" for target in report["targets"]):
        return 1
    return 0


def handle_rebuild_recovery_briefs_command(*, args: Any) -> int:
    paths = HarnessPaths(project_root=Path(args.project_root).resolve(), wiki_root=args.wiki_root)
    ledger = SessionLedger(paths.index_dir / "session_ledger.json")
    records = [
        record
        for record in ledger.list_records("session_finalize")
        if record.status == "completed" and record.artifact_paths.get("packet_json_path")
    ]
    if args.session_id:
        wanted = set(args.session_id)
        records = [record for record in records if record.session_id in wanted]
    result: dict[str, Any] = {
        "dry_run": bool(args.dry_run),
        "sessions": len(records),
        "rebuilt": 0,
        "skipped_missing_packet": [],
        "failed": [],
        "missing_next_step_before": 0,
        "missing_next_step_after": 0,
        "summary_source_after": {},
    }
    for record in records:
        if not Path(record.artifact_paths["packet_json_path"]).is_file():
            # Ledger rows from an older checkout or another OS can point at packets that no longer exist.
            result["skipped_missing_packet"].append(record.session_id)
            continue
        before = _missing_next_step(paths.exports_dir / "recovery" / f"{record.session_id}.json")
        try:
            brief = build_recovery_brief(
                session_id=record.session_id,
                project_root=paths.project_root,
                wiki_root=Path(paths.wiki_root),
                export=not args.dry_run,
            )
        except (OSError, KeyError, ValueError, TypeError) as exc:
            result["failed"].append({"session_id": record.session_id, "error": f"{type(exc).__name__}: {exc}"})
            continue
        result["rebuilt"] += 1
        result["missing_next_step_before"] += int(before)
        result["missing_next_step_after"] += int(
            any(issue.code == "missing_next_step" for issue in (brief.quality_gate.issues if brief.quality_gate else []))
        )
        sources = result["summary_source_after"]
        sources[brief.summary_source] = sources.get(brief.summary_source, 0) + 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for key in ("dry_run", "sessions", "rebuilt", "missing_next_step_before", "missing_next_step_after"):
            print(f"{key}={str(result[key]).lower() if isinstance(result[key], bool) else result[key]}")
        print("summary_source_after=" + (",".join(f"{k}:{v}" for k, v in result["summary_source_after"].items()) or "-"))
        print(f"skipped_missing_packet={len(result['skipped_missing_packet'])}")
        print(f"failed={len(result['failed'])}")
        for failure in result["failed"][:10]:
            print(f"failed_session={failure['session_id']} error={failure['error']}")
    return 1 if result["failed"] else 0


def _missing_next_step(path: Path) -> bool:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    gate = payload.get("quality_gate") if isinstance(payload, dict) else None
    return any(
        isinstance(issue, dict) and issue.get("code") == "missing_next_step" for issue in (gate or {}).get("issues") or []
    )
