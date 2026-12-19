from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from ..derived_indexes import refresh_derived_indexes
from ..llm_runtime import LLMInputSafetyOptions
from ..paths import HarnessPaths
from ..process_lock import InterProcessFileLock
from ..structured_llm import LLM_MODES, LLMUsage, build_structured_llm, parse_stage_models
from ..wiki_compile import DraftRejected, build_draft, load_draft, save_draft
from ..wiki_config import load_wiki_config
from ..wiki_evidence import gather_evidence, load_evidence, plan_reading
from ..wiki_pages import collect_durable_wiki_pages
from ..wiki_publish import PublishRefused, compile_dir_for, plan_publish, publish
from ..wiki_topics import WikiTopic, load_topics, page_key, save_topic


def register_wiki_compile_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Callable[[argparse.ArgumentParser], None],
) -> None:
    parser = subparsers.add_parser(
        "wiki-compile",
        help="Write one checked wiki page per topic from all related conversations",
        description=(
            "Without an action: list the topics in <wiki>/_system/topics.json and how much is unread (no LLM). "
            "--build reads new messages, writes the page and checks every sentence; the result is a draft. "
            "--publish shows what the draft changes in the wiki, and writes it with --yes."
        ),
    )
    add_project_root_argument(parser)
    parser.add_argument("--wiki-root", required=True, help="Wiki folder")
    parser.add_argument("--topic", action="append", default=None, help="Page name of a topic (repeatable; default: all)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--define", default=None, metavar="FILE", help="Add or replace topics from a JSON object or list")
    action.add_argument("--build", action="store_true", help="Make drafts for topics with new evidence (uses an LLM)")
    action.add_argument("--publish", action="store_true", help="Show how the drafts change the wiki")
    parser.add_argument("--yes", action="store_true", help="With --publish: write the changes")
    parser.add_argument("--force", action="store_true", help="With --build: write again without new evidence")
    parser.add_argument(
        "--overwrite-edits", action="store_true", help="With --publish: replace a page someone edited by hand"
    )
    parser.add_argument("--llm", choices=LLM_MODES, default="auto", help="CLI that reads, writes and checks")
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="STAGE:CLI=MODEL[@EFFORT]",
        help=(
            "Model of one stage (read, write, check) for one CLI (codex, claude), e.g. read:codex=gpt-6.1-terra@low; "
            "repeatable. Default: gpt-6.2-sol for Codex; haiku reads and sonnet writes and checks for Claude"
        ),
    )
    parser.add_argument("--codex-cli-command", default=None, help="Codex executable")
    parser.add_argument("--claude-cli-command", default=None, help="Claude Code executable")
    parser.add_argument("--timeout-seconds", type=int, default=900, help="Limit per LLM call (default 900)")
    parser.add_argument("--workers", type=int, default=4, help="LLM calls at the same time (default 4)")


def handle_wiki_compile_command(*, args: Any, llm: Any = None) -> int:
    paths = HarnessPaths(project_root=Path(args.project_root).resolve(), wiki_root=Path(args.wiki_root).resolve())
    if not Path(paths.wiki_root).is_dir():
        print(f"wiki folder not found: {paths.wiki_root}")
        return 2
    if args.yes and not args.publish:
        print("--yes only goes with --publish")
        return 2
    try:
        if args.define:
            return _define(paths, Path(args.define))
        topics = _selected(load_topics(paths.wiki_root), args.topic)
    except (OSError, ValueError) as exc:
        print(exc)
        return 2
    if not topics:
        print("no topics; add one with --define FILE")
        return 0
    if args.publish:
        return _publish(paths, topics, write=args.yes, overwrite_edits=args.overwrite_edits)
    if args.build:
        usage = LLMUsage()
        try:
            models = parse_stage_models(args.model)
        except ValueError as exc:
            print(exc)
            return 2
        llm = llm or build_structured_llm(
            mode=args.llm,
            project_root=paths.project_root,
            codex_command=args.codex_cli_command,
            claude_command=args.claude_cli_command,
            timeout_seconds=args.timeout_seconds,
            models=models,
            usage=usage,
        )
        if llm is None:
            print("no LLM CLI found; give --codex-cli-command or --claude-cli-command")
            return 2
        result = _build(paths, topics, llm=llm, force=args.force, workers=args.workers)
        for line in usage.lines():
            print(line)
        return result
    return _status(paths, topics)


def _define(paths: HarnessPaths, file: Path) -> int:
    payload = json.loads(file.read_text(encoding="utf-8-sig"))
    topics = [WikiTopic.from_dict(item) for item in (payload if isinstance(payload, list) else [payload])]
    for topic in topics:
        path = save_topic(paths.wiki_root, topic)
        print(f"defined={topic.page} file={path}")
    return 0


def _selected(topics: list[WikiTopic], names: list[str] | None) -> list[WikiTopic]:
    if not names:
        return topics
    by_key = {page_key(topic.page): topic for topic in topics}
    unknown = [name for name in names if page_key(name) not in by_key]
    if unknown:
        raise ValueError(f"unknown topic: {', '.join(unknown)}")
    return [by_key[page_key(name)] for name in dict.fromkeys(names)]


def _status(paths: HarnessPaths, topics: list[WikiTopic]) -> int:
    compile_dir = compile_dir_for(paths.project_root)
    evidence = {topic.page: load_evidence(compile_dir, topic.page) for topic in topics}
    jobs = plan_reading(paths.project_root, topics, evidence, safety=LLMInputSafetyOptions())
    for topic in topics:
        unread = sum(len(job.unread.get(topic.page, ())) for job in jobs)
        draft = load_draft(compile_dir, topic.page)
        state = "none" if draft is None else "ready"
        if draft is not None and draft.evidence_digest != evidence[topic.page].digest:
            state = "outdated"
        print(f"topic={topic.page} notes={len(evidence[topic.page].notes)} unread_messages={unread} draft={state}")
    print(f"llm_calls_to_read={len(jobs)}")
    return 0


def _build(paths: HarnessPaths, topics: list[WikiTopic], *, llm: Any, force: bool, workers: int) -> int:
    compile_dir = compile_dir_for(paths.project_root)
    safety = LLMInputSafetyOptions()
    language = load_wiki_config(paths.wiki_root).default_language
    failed = False
    with InterProcessFileLock(paths.index_dir / "wiki_compile.lock", timeout_seconds=5.0):
        evidence = {topic.page: load_evidence(compile_dir, topic.page) for topic in topics}
        jobs = plan_reading(paths.project_root, topics, evidence, safety=safety)
        print(f"llm_calls_to_read={len(jobs)}", flush=True)
        try:
            gather_evidence(
                jobs,
                evidence,
                llm=llm,
                compile_dir=compile_dir,
                language=language,
                safety=safety,
                workers=workers,
                report=lambda line: print(line, flush=True),
            )
        except Exception as exc:  # noqa: BLE001 - usage limit, timeout: what was read is saved
            print(f"reading stopped: {exc}\nRun the same command again to continue.")
            return 1
        stems = [path.stem for path in collect_durable_wiki_pages(paths.wiki_root)]
        all_topics = load_topics(paths.wiki_root)
        replaced = {page_key(name) for topic in all_topics for name in topic.replaces}
        linkable = list(dict.fromkeys([*(t.page for t in all_topics), *(s for s in stems if page_key(s) not in replaced)]))
        for topic in topics:
            previous = load_draft(compile_dir, topic.page)
            if previous is not None and previous.evidence_digest == evidence[topic.page].digest and not force:
                print(f"topic={topic.page} unchanged")
                continue
            try:
                draft = build_draft(
                    topic,
                    evidence[topic.page],
                    other_pages=[name for name in linkable if page_key(name) != page_key(topic.page)],
                    llm=llm,
                    language=language,
                    previous=previous,
                    workers=workers,
                    report=lambda line: print(line, flush=True),
                )
            except (DraftRejected, RuntimeError, OSError, ValueError) as exc:
                print(f"topic={topic.page} failed: {exc}")
                failed = True
                continue
            preview = save_draft(compile_dir, draft)
            print(
                f"topic={topic.page} claims={draft.counts['claims']} corrected={draft.counts['corrected']} "
                f"removed={draft.counts['removed']} sessions={len(draft.sources)} preview={preview}"
            )
            for item in draft.removed:
                print(f"  removed ({item['verdict']}): {item['claim'][:100]} - {item['reason']}")
    return 1 if failed else 0


def _publish(paths: HarnessPaths, topics: list[WikiTopic], *, write: bool, overwrite_edits: bool) -> int:
    compile_dir = compile_dir_for(paths.project_root)
    failed = False
    changed = False
    for topic in topics:
        draft = load_draft(compile_dir, topic.page)
        if draft is None:
            print(f"topic={topic.page} no draft; run --build")
            continue
        backup = None
        try:
            if write:
                plan, backup = publish(paths, topic, draft, overwrite_edits=overwrite_edits)
                changed = changed or backup is not None
            else:
                plan = plan_publish(paths, topic, draft, overwrite_edits=overwrite_edits)
        except PublishRefused as exc:
            print(f"topic={topic.page} refused: {exc}")
            failed = True
            continue
        print(f"page={plan.target.name} chars={len(plan.writes[plan.target])}")
        for path in plan.removes:
            print(f"  replaces={path.name}")
        for path in plan.relinked:
            print(f"  links_updated={path.name}")
        if backup is not None:
            print(f"  backup={backup}")
        elif write:
            print("  already published")
    if changed:
        refresh_derived_indexes(paths.project_root, paths.wiki_root)
    elif not write:
        print("Nothing was changed; add --yes to publish.")
    return 1 if failed else 0
