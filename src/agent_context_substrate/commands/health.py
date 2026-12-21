from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
from typing import Any, Callable

from ..health import collect_health, render_health_markdown
from ..ledger import SessionLedger
from ..paths import HarnessPaths
from ..recovery import build_recovery_brief, export_recovery_brief
from ..safe_paths import safe_child_path
from ..process_lock import InterProcessFileLock
from ..episode_recovery import NoUsableMessages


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
    rebuild.add_argument("--episodes", action="store_true", help="Use evidence-bound incremental episode recovery")
    rebuild.add_argument(
        "--preview-dir", type=Path, help="Save private before/after copies outside the project during a dry run"
    )
    rebuild.add_argument("--apply-preview", type=Path, help="Apply only matching, reviewed --session-id previews")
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
    if args.episodes and not args.dry_run and not (args.apply_preview and args.session_id):
        raise SystemExit("use --episodes --dry-run first, then --apply-preview DIR --session-id ID")
    if args.preview_dir and not args.dry_run or args.apply_preview and (args.dry_run or not args.episodes):
        raise SystemExit("--preview-dir requires --dry-run; --apply-preview requires --episodes without --dry-run")
    folder = args.preview_dir or args.apply_preview
    if folder and (
        folder.resolve().is_relative_to(paths.project_root)
        or folder.resolve().is_relative_to(paths.wiki_root.resolve())
    ):
        raise SystemExit("keep private review copies outside the project and wiki")
    if args.preview_dir:
        folder.mkdir(parents=True, exist_ok=False)
    ledger = SessionLedger(paths.index_dir / "session_ledger.json")
    records = [
        record
        for record in ledger.list_records("session_finalize")
        if record.status == "completed" and record.artifact_paths.get("packet_json_path")
    ]
    if args.session_id:
        wanted = set(args.session_id)
        records = [record for record in records if record.session_id in wanted]
        if args.apply_preview and wanted != {record.session_id for record in records}:
            raise SystemExit("unknown or incomplete session in selection")
    result: dict[str, Any] = {
        "dry_run": bool(args.dry_run),
        "sessions": len(records),
        "rebuilt": 0,
        "skipped_missing_packet": [],
        "skipped_no_messages": [],
        "failed": [],
        "missing_next_step_before": 0,
        "missing_next_step_after": 0,
        "summary_source_after": {},
        "episode_states": {},
        "episode_count": 0,
    }
    for record in records:
        if not Path(record.artifact_paths["packet_json_path"]).is_file():
            # Ledger rows from an older checkout or another OS can point at packets that no longer exist.
            result["skipped_missing_packet"].append(record.session_id)
            continue
        try:
            guard = (
                InterProcessFileLock(paths.index_dir / "codex_finalize.lock") if args.apply_preview else nullcontext()
            )
            with guard:
                target = safe_child_path(paths.exports_dir / "recovery", record.session_id, ".json")
                before = _missing_next_step(target)
                old = target.read_text(encoding="utf-8") if folder and target.exists() else None
                brief = build_recovery_brief(
                    session_id=record.session_id,
                    project_root=paths.project_root,
                    wiki_root=Path(paths.wiki_root),
                    export=not args.dry_run and not args.episodes,
                    episodes=args.episodes,
                )
                if folder:
                    copy = safe_child_path(folder, record.session_id, ".json")
                    preview = {"before": json.loads(old) if old is not None else None, "after": brief.to_dict()}
                    if args.preview_dir:
                        copy.write_text(json.dumps(preview, ensure_ascii=False, indent=2), encoding="utf-8")
                    else:
                        if (
                            json.loads(copy.read_text(encoding="utf-8")) != preview
                            or (target.read_text(encoding="utf-8") if target.exists() else None) != old
                        ):
                            raise ValueError("preview or current brief changed; prepare a fresh preview")
                        export_recovery_brief(brief, paths)
            if brief.episode_recovery:
                state = brief.episode_recovery["state"]
                states = result["episode_states"]
                states[state] = states.get(state, 0) + 1
                result["episode_count"] += len(brief.episode_recovery["episodes"])
        except NoUsableMessages:
            result["skipped_no_messages"].append(record.session_id)
            continue
        except (OSError, KeyError, ValueError, TypeError) as exc:
            result["failed"].append({"session_id": record.session_id, "error": f"{type(exc).__name__}: {exc}"})
            continue
        result["rebuilt"] += 1
        result["missing_next_step_before"] += int(before)
        result["missing_next_step_after"] += int(
            any(
                issue.code == "missing_next_step" for issue in (brief.quality_gate.issues if brief.quality_gate else [])
            )
        )
        sources = result["summary_source_after"]
        sources[brief.summary_source] = sources.get(brief.summary_source, 0) + 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for key in ("dry_run", "sessions", "rebuilt", "missing_next_step_before", "missing_next_step_after"):
            print(f"{key}={str(result[key]).lower() if isinstance(result[key], bool) else result[key]}")
        print(
            "summary_source_after=" + (",".join(f"{k}:{v}" for k, v in result["summary_source_after"].items()) or "-")
        )
        print(f"skipped_missing_packet={len(result['skipped_missing_packet'])}")
        print(f"skipped_no_messages={len(result['skipped_no_messages'])}")
        if args.episodes:
            print(f"episode_count={result['episode_count']}")
            print(f"episode_states={result['episode_states']}")
        print(f"failed={len(result['failed'])}")
        for failure in result["failed"][:10]:
            print(f"failed_session={failure['session_id']} error={failure['error']}")
    return 1 if result["failed"] or (args.apply_preview and result["rebuilt"] != len(records)) else 0


def _missing_next_step(path: Path) -> bool:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    gate = payload.get("quality_gate") if isinstance(payload, dict) else None
    return any(
        isinstance(issue, dict) and issue.get("code") == "missing_next_step"
        for issue in (gate or {}).get("issues") or []
    )
