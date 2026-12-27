"""CLI for the guarded project search pilot."""

from __future__ import annotations

import json
from pathlib import Path


def register(parser):
    actions = parser.add_subparsers(dest="operation", required=True)
    for name in ("prepare", "status", "activate", "rollback", "replay", "restore-wiki"):
        command = actions.add_parser(name)
        command.add_argument("--project-id", required=True)
        command.add_argument("--project-root", required=True, type=Path)
        command.add_argument("--wiki-root", required=True, type=Path)
        if name == "prepare":
            command.add_argument("--queries", required=True, type=Path, help="Local JSON array of comparison queries")
            command.add_argument("--restart", action="store_true", help="Keep an interrupted copy and start another")
        if name in ("activate", "restore-wiki"):
            command.add_argument("--reviewed-run", required=True, help="Run ID from the comparison report")
        if name == "restore-wiki":
            command.add_argument("--page", required=True, help="Wiki-relative Markdown page")
            command.add_argument("--expected-sha256", required=True, help="Previously verified post-change fingerprint")


def handle_migration(args) -> int:
    from ..migration import Migration

    try:
        migration = Migration(args.project_root.expanduser(), args.wiki_root.expanduser(), args.project_id)
        match args.operation:
            case "prepare":
                queries = json.loads(args.queries.read_text(encoding="utf-8-sig"))
                result = migration.prepare(queries, restart=args.restart)
            case "activate":
                result = migration.activate(args.reviewed_run)
            case "restore-wiki":
                result = migration.restore_wiki(args.page, args.expected_sha256, args.reviewed_run)
            case "rollback":
                result = migration.rollback()
            case "replay":
                result = migration.replay()
            case "status":
                result = migration.status()
    except OSError as exc:
        raise SystemExit(f"migration: {type(exc).__name__}; check roots, file permissions and snapshot") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise SystemExit(f"migration: {exc}") from exc
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if result.get("phase") == "blocked" else 0
