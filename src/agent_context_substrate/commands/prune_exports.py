from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from ..artifact_archive import apply_prune, plan_prune
from ..paths import HarnessPaths
from ..process_lock import LockTimeoutError


def register_prune_exports_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Callable[[argparse.ArgumentParser], None],
) -> None:
    parser = subparsers.add_parser(
        "prune-exports",
        help="Compress old raw and evidence exports (lossless)",
        description=(
            "Gzip raw session exports and evidence bundles that were last written more than N days ago. "
            "ACS keeps reading the compressed files. Only previews unless --yes is given."
        ),
    )
    add_project_root_argument(parser)
    parser.add_argument("--older-than-days", type=float, default=30.0, help="Age limit in days (default 30)")
    parser.add_argument(
        "--include-tmp", action="store_true", help="Also delete old data/exports/tmp-* folders (smoke-test leftovers)"
    )
    parser.add_argument("--yes", action="store_true", help="Write the changes")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of text")


def handle_prune_exports_command(*, args: Any) -> int:
    paths = HarnessPaths(project_root=Path(args.project_root).resolve())
    if args.older_than_days < 0:
        print("--older-than-days must not be negative")
        return 2
    options = {"older_than_days": args.older_than_days, "include_tmp": args.include_tmp}
    if not args.yes:
        plan = plan_prune(paths, **options)
        report: dict[str, Any] = {
            "dry_run": True,
            "to_archive": len(plan.archive),
            "bytes": sum(path.stat().st_size for path in plan.archive),
            "tmp_dirs": [path.name for path in plan.tmp_dirs],
        }
    else:
        try:
            report = {"dry_run": False, **apply_prune(paths, **options).to_dict()}
        except LockTimeoutError:
            print("A session is being finalized; try again in a moment.")
            return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for key, value in report.items():
            if key == "failed":
                print(f"failed={len(value)}")
                for failure in value[:10]:
                    print(f"failed_path={failure['path']} error={failure['error']}")
            elif isinstance(value, list):
                print(f"{key}={','.join(value) or '-'}")
            else:
                print(f"{key}={str(value).lower() if isinstance(value, bool) else value}")
        if report["dry_run"]:
            print("Nothing was changed; add --yes to apply.")
    return 1 if report.get("failed") else 0
