"""One-time cleanup of wiki pages written before ``wiki_page_body``'s layout."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import re

from .paths import HarnessPaths
from .process_lock import InterProcessFileLock, shared_wiki_writer_lock_path
from .wiki_page_body import (
    WikiPageBody,
    lead_quote,
    mentioned_pages,
    page_summary,
    parse_page_body,
    rewrite_page_body,
    set_lead_quote,
    split_frontmatter,
)
from .wiki_pages import collect_durable_wiki_pages, frontmatter_fields
from .wiki_registration import is_generated_summary


_OLD_EVIDENCE = re.compile(r"^- `(?:claim|packet):[^`]+`$", re.MULTILINE)
_INDEX_ENTRY = re.compile(r"^(- \[\[([^\]|#]+)\]\] — )(.*)$")
_TEST_PAGE = re.compile(r"(?i)canary|smoke")


@dataclass(frozen=True)
class PageChange:
    path: Path
    before: str
    after: str
    current: int = 0
    earlier: int = 0


@dataclass
class TidyPlan:
    pages: list[PageChange] = field(default_factory=list)
    index: PageChange | None = None
    without_definition: list[str] = field(default_factory=list)
    test_pages: list[str] = field(default_factory=list)

    @property
    def changes(self) -> list[PageChange]:
        return [*self.pages, *([self.index] if self.index else [])]


def plan_wiki_tidy(paths: HarnessPaths, *, definitions: Mapping[str, str] | None = None) -> TidyPlan:
    """``definitions`` maps a page name to the one-line definition to add where none exists."""

    wiki_root = Path(paths.wiki_root)
    plan = TidyPlan()
    pages = collect_durable_wiki_pages(wiki_root)
    stems = [path.stem for path in pages if not _TEST_PAGE.search(path.stem)]
    dates = _applied_dates(paths)
    summaries: dict[str, tuple[str, str]] = {}  # page -> (summary before, summary after)
    for path in pages:
        before = _read(path)
        relative = path.relative_to(wiki_root).as_posix()
        after = before
        if _OLD_EVIDENCE.search(split_frontmatter(before)[1]):
            after = rewrite_page_body(
                before,
                language=frontmatter_fields(path).get("lang", "en"),
                edit=lambda page, stem=path.stem, target=relative: _upgrade(page, stem, stems, dates.get(target, {})),
            )
        definition = (definitions or {}).get(path.stem, "").strip()
        if definition and not lead_quote(parse_page_body(split_frontmatter(after)[1]).preamble):
            after = rewrite_page_body(
                after,
                language=frontmatter_fields(path).get("lang", "en"),
                edit=lambda page, text=definition: set_lead_quote(page, text),
            )
        body = parse_page_body(split_frontmatter(after)[1])
        if after != before:
            plan.pages.append(PageChange(path, before, after, len(body.current), len(body.earlier)))
        summaries[path.stem] = (page_summary(before), page_summary(after))
        if not lead_quote(body.preamble):
            plan.without_definition.append(relative)
        if _TEST_PAGE.search(path.stem):
            plan.test_pages.append(relative)
    index_path = wiki_root / "index.md"
    if index_path.is_file():
        before = _read(index_path)
        after = _tidy_index(before, summaries)
        if after != before:
            plan.index = PageChange(index_path, before, after)
    return plan


def apply_wiki_tidy(
    paths: HarnessPaths, *, definitions: Mapping[str, str] | None = None, now: datetime | None = None
) -> tuple[TidyPlan, Path | None]:
    """Write the plan under the wiki writer locks, after copying every changed file aside."""

    wiki_root = Path(paths.wiki_root)
    with InterProcessFileLock(paths.index_dir / "wiki_writer.lock", timeout_seconds=30.0):
        with InterProcessFileLock(shared_wiki_writer_lock_path(wiki_root), timeout_seconds=30.0):
            plan = plan_wiki_tidy(paths, definitions=definitions)
            if not plan.changes:
                return plan, None
            stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%S%fZ")
            backup = paths.data_dir / "wiki_patches" / "tidy-backups" / stamp
            for change in plan.changes:
                saved = backup / change.path.relative_to(wiki_root)
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(change.path.read_bytes())
            written: list[PageChange] = []
            try:
                for change in plan.changes:
                    written.append(change)
                    newline = "\r\n" if b"\r\n" in change.path.read_bytes() else "\n"
                    _write_atomic(change.path, change.after.replace("\n", newline).encode("utf-8"))
            except OSError:
                for change in written:
                    _write_atomic(change.path, (backup / change.path.relative_to(wiki_root)).read_bytes())
                raise
            return plan, backup


def _upgrade(page: WikiPageBody, stem: str, stems: list[str], dates: dict[str, str]) -> None:
    for source in page.sources:
        source.date = source.date or dates.get(source.key, "")
    # The old writer linked up to three arbitrary pages when nothing was related.
    if len(page.related) <= 3 and all(re.fullmatch(r"- \[\[[^\]]+\]\]", line) for line in page.related):
        texts = [statement.text for statement in [*page.current, *page.earlier]]
        page.related = [f"- [[{name}]]" for name in mentioned_pages(texts, stems, exclude=stem)]


def _tidy_index(text: str, summaries: dict[str, tuple[str, str]]) -> str:
    lines: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        match = _INDEX_ENTRY.match(line)
        previous, summary = summaries.get(match.group(2), ("", "")) if match else ("", "")
        if match and summary and (is_generated_summary(match.group(3)) or match.group(3) == previous):
            if match.group(2) in seen:
                continue
            line = match.group(1) + summary
        if match:
            seen.add(match.group(2))
        lines.append(line)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def _applied_dates(paths: HarnessPaths) -> dict[str, dict[str, str]]:
    """target page -> packet id -> date of its last applied patch."""

    dates: dict[str, dict[str, str]] = {}
    log = paths.data_dir / "wiki_patches" / "applied.jsonl"
    for line in log.read_text(encoding="utf-8").splitlines() if log.is_file() else []:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            target = str(record.get("target", "")).replace("\\", "/")
            dates.setdefault(target, {})[str(record.get("packet_id", ""))] = str(record.get("created_at", ""))[:10]
    return dates


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _write_atomic(path: Path, content: bytes) -> None:
    temporary = path.with_name(f".{path.name}.tidy.tmp")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
