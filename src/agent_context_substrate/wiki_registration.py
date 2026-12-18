from __future__ import annotations

from datetime import date
from pathlib import Path
import re

from .paths import HarnessPaths


def upsert_index_entry(index_path: Path, section_heading: str, entry_line: str) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    if not index_path.exists():
        index_path.write_text("# Wiki Index\n", encoding="utf-8")
    lines = index_path.read_text(encoding="utf-8").splitlines()
    if entry_line in lines:
        return

    section_line = f"## {section_heading}"
    try:
        section_index = lines.index(section_line)
    except ValueError:
        if lines and lines[-1] != "":
            lines.append("")
        lines.extend([section_line, entry_line])
        index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return

    section_end = section_index + 1
    while section_end < len(lines) and not lines[section_end].startswith("## "):
        section_end += 1

    empty_marker = "<!-- empty -->"
    if empty_marker in lines[section_index + 1:section_end]:
        empty_index = lines.index(empty_marker, section_index + 1, section_end)
        lines[empty_index] = entry_line
        while empty_index + 1 < len(lines) and lines[empty_index + 1] == "":
            del lines[empty_index + 1]
        index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return

    lines.insert(section_end, entry_line)
    index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


_INDEX_ENTRY = re.compile(r"^- \[\[([^\]|#]+)\]\] — (.*)$")
_GENERATED_SUMMARY = re.compile(r"^(?:Claim atom \S+ may update durable wiki knowledge|Applied ACS wiki patch)")


def is_generated_summary(summary: str) -> bool:
    """Index text ACS used to write, which says nothing about the page."""

    return bool(_GENERATED_SUMMARY.match(summary))


def upsert_page_index_entry(
    index_path: Path, section_heading: str, *, slug: str, summary: str, previous_summary: str = "", authored: bool = False
) -> None:
    """Keep one index line per page.

    An existing line is refreshed when ACS wrote it (a generated text, or the page's
    previous summary) or when the page itself has an ``authored`` definition. Any other
    text is a person's and stays.
    """

    lines = index_path.read_text(encoding="utf-8").splitlines() if index_path.exists() else []
    entries = [(number, match.group(2)) for number, line in enumerate(lines) if (match := _INDEX_ENTRY.match(line)) and match.group(1) == slug]
    if not entries:
        upsert_index_entry(index_path, section_heading, f"- [[{slug}]] — {summary}")
        return
    replaceable = [
        number for number, text in entries if authored or is_generated_summary(text) or text == previous_summary
    ]
    personal = [number for number, _text in entries if number not in replaceable]
    if not personal:
        lines[replaceable.pop(0)] = f"- [[{slug}]] — {summary}"
    updated = [line for number, line in enumerate(lines) if number not in replaceable]
    index_path.write_text("\n".join(updated) + "\n", encoding="utf-8")


def append_log_entry(log_path: Path, heading: str, bullet_lines: list[str]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    existing = log_path.read_text(encoding="utf-8") if log_path.exists() else "# Wiki Log\n"
    if existing and not existing.endswith("\n"):
        existing += "\n"
    entry = "\n".join([heading, *bullet_lines]) + "\n"
    log_path.write_text(existing + ("\n" if existing.strip() else "") + entry, encoding="utf-8")


def register_promoted_page(
    *,
    paths: HarnessPaths,
    section_heading: str,
    slug: str,
    summary: str,
    output_path: Path,
    command_name: str,
    extra_lines: list[str] | None = None,
    previous_summary: str | None = None,
    authored_summary: bool = False,
) -> None:
    """``previous_summary`` (even empty) keeps one index line per page instead of adding another."""

    index_path = paths.wiki_root / "index.md"
    if previous_summary is None:
        upsert_index_entry(index_path, section_heading, f"- [[{slug}]] — {summary}")
    else:
        upsert_page_index_entry(
            index_path,
            section_heading,
            slug=slug,
            summary=summary,
            previous_summary=previous_summary,
            authored=authored_summary,
        )
    bullet_lines = [f"- Created/updated: `{output_path.relative_to(paths.wiki_root).as_posix()}`"]
    bullet_lines.extend(list(extra_lines or []))
    append_log_entry(
        paths.wiki_root / "log.md",
        f"## [{date.today().isoformat()}] {command_name} | {slug}",
        bullet_lines,
    )
