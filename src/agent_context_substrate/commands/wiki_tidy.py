from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from ..derived_indexes import refresh_derived_indexes
from ..paths import HarnessPaths
from ..wiki_tidy import apply_wiki_tidy, plan_wiki_tidy


def register_wiki_tidy_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Callable[[argparse.ArgumentParser], None],
) -> None:
    parser = subparsers.add_parser(
        "wiki-tidy",
        help="Merge repeated sections of old wiki pages into one readable body",
        description=(
            "Rewrite pages that ACS wrote by appending a section per update: one current section, superseded "
            "statements collapsed, one footnote per session. Also fixes generated index lines. "
            "Only previews unless --yes is given; changed files are backed up first."
        ),
    )
    add_project_root_argument(parser)
    parser.add_argument("--wiki-root", required=True, help="Wiki folder")
    parser.add_argument(
        "--definitions", default=None, help='JSON file {"page name": "one-line definition"} for pages without one'
    )
    parser.add_argument("--yes", action="store_true", help="Write the changes")


def handle_wiki_tidy_command(*, args: Any) -> int:
    paths = HarnessPaths(project_root=Path(args.project_root).resolve(), wiki_root=Path(args.wiki_root).resolve())
    if not Path(paths.wiki_root).is_dir():
        print(f"wiki folder not found: {paths.wiki_root}")
        return 2
    definitions: dict[str, str] = {}
    if args.definitions:
        try:
            loaded = json.loads(Path(args.definitions).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            print(f"cannot read definitions: {exc}")
            return 2
        if not isinstance(loaded, dict) or not all(isinstance(value, str) for value in loaded.values()):
            print("definitions must be a JSON object of page name to text")
            return 2
        definitions = loaded
    backup = None
    if args.yes:
        plan, backup = apply_wiki_tidy(paths, definitions=definitions)
        if plan.changes:
            refresh_derived_indexes(paths.project_root, paths.wiki_root)
    else:
        plan = plan_wiki_tidy(paths, definitions=definitions)
    print(f"dry_run={str(not args.yes).lower()}")
    print(f"pages={len(plan.pages)}")
    print(f"index_changed={str(plan.index is not None).lower()}")
    for change in plan.pages:
        print(
            f"page={change.path.name} chars={len(change.before)}->{len(change.after)} "
            f"current={change.current} earlier={change.earlier}"
        )
    for name in plan.without_definition:
        print(f"no_definition={name}")
    for name in plan.test_pages:
        print(f"looks_like_test_page={name}")
    if backup is not None:
        print(f"backup={backup}")
    elif not args.yes and plan.changes:
        print("Nothing was changed; add --yes to apply.")
    return 0
