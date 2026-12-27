from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from ..session_start import (
    DEFAULT_MAX_AGE_DAYS,
    DEFAULT_MAX_CHARS,
    find_recent_recovery_brief,
    render_session_start_context,
)


def register_session_context_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Callable[[argparse.ArgumentParser], None],
) -> None:
    parser = subparsers.add_parser(
        "session-context",
        help="Show the recovery brief a new session in a workspace would receive (read-only)",
        description=(
            "Preview the recovery brief for Claude Code or opt-in Codex SessionStart. Select the latest work "
            "from a session whose working directory is --cwd or a folder inside it."
        ),
    )
    add_project_root_argument(parser)
    parser.add_argument("--cwd", default=".", help="Workspace folder of the new session (default: current folder)")
    parser.add_argument("--exclude-session-id", default="", help="Skip this session id (the new session itself)")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="Character budget for the context")
    parser.add_argument(
        "--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS, help="Ignore older sessions (finalization time for legacy exports)"
    )
    parser.add_argument("--json", action="store_true", help="Print the match and the rendered text as JSON")


def handle_session_context_command(*, args: Any) -> int:
    cwd = str(Path(args.cwd).expanduser().resolve(strict=False))
    found = find_recent_recovery_brief(
        Path(args.project_root).resolve(),
        cwd=cwd,
        exclude_session_id=args.exclude_session_id,
        max_age_days=args.max_age_days,
    )
    text = render_session_start_context(found, max_chars=args.max_chars) if found else ""
    if args.json:
        payload = {
            "cwd": cwd,
            "found": found is not None,
            "session_id": found.session_id if found else "",
            "session_cwd": found.session_cwd if found else "",
            "updated_at": found.updated_at if found else "",
            "brief_path": str(found.brief_path) if found else "",
            "chars": len(text),
            "context": text,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif found is None:
        print(f"No recovery brief from the last {args.max_age_days:g} days for {cwd}.")
    else:
        print(text)
    return 0
