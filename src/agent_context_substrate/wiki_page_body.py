"""Readable wiki page bodies: one current section that is updated, not appended to.

A page body is a lead quote (``> one-line definition``), human prose, and sections that
ACS manages::

    ## 현재 이해            statements, each with a footnote for the session it came from
    ## 이전 기록            collapsed callout with statements a later revision left out
    ## 관련 문서
    ## 출처와 근거          one footnote per session

When a session is finalized again, its new statements replace its old ones. Old
statements the new revision does not repeat move to the earlier notes; nothing a person
wrote is changed. Pages from before this layout, with one "Current Understanding" block
appended per write, are read as a series of revisions and folded the same way.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
import re


HEADINGS = {
    "ko": {"current": "현재 이해", "earlier": "이전 기록", "related": "관련 문서", "sources": "출처와 근거"},
    "en": {
        "current": "Current Understanding",
        "earlier": "Earlier Notes",
        "related": "Related Pages",
        "sources": "Sources and Evidence",
    },
}
_SECTION_BY_HEADING = {text.casefold(): key for names in HEADINGS.values() for key, text in names.items()}
_FENCE = re.compile(r"^\s*(```|~~~)")
_TRAILING_FOOTNOTES = re.compile(r"(?:\s*\[\^\d+\])+$")
_FOOTNOTE_DEFINITION = re.compile(r"^\[\^(\d+)\]:\s*(.*)$")
_OLD_SOURCE_LINE = re.compile(r"^- `((?:claim|packet|[a-z]+-session|codex-thread):[^`]+)`$")
_CALLOUT_TITLE = re.compile(r"^> \[!note\]- ")
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
# Same wording within this similarity (and the same numbers) is one statement.
_SAME_STATEMENT = 0.85
# An old statement this close to a current one, with no number of its own, adds nothing.
_COVERED_STATEMENT = 0.55
_SUMMARY_CHARS = 100


@dataclass
class Statement:
    text: str
    sources: list[str] = field(default_factory=list)


@dataclass
class Source:
    """Where statements came from: one agent session (packet)."""

    key: str
    refs: list[str] = field(default_factory=list)
    date: str = ""


@dataclass
class WikiPageBody:
    preamble: list[str] = field(default_factory=list)
    prose: list[str] = field(default_factory=list)  # non-bullet text a person put in the current section
    current: list[Statement] = field(default_factory=list)
    earlier: list[Statement] = field(default_factory=list)
    other: list[str] = field(default_factory=list)  # human sections after the managed ones
    related: list[str] = field(default_factory=list)
    source_notes: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)

    @property
    def summary(self) -> str:
        """The lead quote under the title, else the first current statement."""

        return lead_quote(self.preamble) or (self.current[0].text if self.current else "")


def source_key(evidence: Sequence[str]) -> str:
    for ref in evidence:
        if ref.startswith("packet:"):
            return ref.removeprefix("packet:").split("#", 1)[0]
    for ref in evidence:
        if not ref.startswith("claim:"):
            return ref.split(":", 1)[-1].split("#", 1)[0]
    for ref in evidence:
        return re.sub(r"-claim-\d+$", "", ref.removeprefix("claim:"))
    return ""


def parse_page_body(body: str) -> WikiPageBody:
    page = WikiPageBody()
    blocks: list[tuple[list[Statement], list[str]]] = []  # (statements, old-format evidence refs)
    labels: dict[str, str] = {}
    footnotes: dict[str, Source] = {}
    cited: list[tuple[Statement, list[str]]] = []
    started = False
    for heading, lines in _sections(body):
        section = _SECTION_BY_HEADING.get(heading.removeprefix("## ").strip().casefold(), "") if heading else ""
        if not section:
            target = page.other if started else page.preamble
            target.extend([heading, *lines] if heading else lines)
            continue
        started = True
        if section == "current":
            statements, prose = _statements(lines)
            page.prose.extend(prose)
            blocks.append((statements, []))
            cited.extend((statement, _pop_labels(statement)) for statement in statements)
        elif section == "earlier":
            # Only the callout ACS writes is ours; anything else in the section is a person's.
            if any(_CALLOUT_TITLE.match(line) for line in lines):
                quoted = [line[2:] if line.startswith("> ") else line.lstrip(">") for line in lines if line.startswith(">")]
                statements, _title = _statements(quoted)
                page.earlier.extend(statements)
                cited.extend((statement, _pop_labels(statement)) for statement in statements)
                lines = [line for line in lines if not line.startswith(">")]
            if any(line.strip() for line in lines):
                page.other.extend([heading, *lines])
        elif section == "related":
            page.related.extend(line for line in lines if line.strip() and line not in page.related)
        else:
            refs: list[str] = []
            for line in lines:
                definition = _FOOTNOTE_DEFINITION.match(line)
                old = _OLD_SOURCE_LINE.match(line)
                if definition:
                    source = _parse_footnote(definition.group(2))
                    if source is None:
                        page.source_notes.append(line)
                    else:
                        labels[definition.group(1)] = source.key
                        footnotes.setdefault(source.key, source)
                elif old:
                    refs.append(old.group(1))
                elif line.strip() and line.strip() != "- review required before these claims are promoted":
                    page.source_notes.append(line)
            if refs and blocks:
                blocks[-1][1].extend(refs)
            elif refs:
                page.source_notes.extend(f"- `{ref}`" for ref in refs)
    for statement, numbers in cited:
        known = [labels[number] for number in numbers if number in labels]
        if len(known) == len(numbers):
            statement.sources = _unique(known)
        else:  # a footnote we did not write: leave it in the text
            statement.text += "".join(f"[^{number}]" for number in numbers)
    page.sources = list(footnotes.values())
    for statements, refs in blocks:
        if refs:
            merge_revision(page, texts=[statement.text for statement in statements], evidence=refs)
        else:
            page.current.extend(statements)
    return page


def merge_revision(
    page: WikiPageBody,
    *,
    texts: Iterable[str],
    evidence: Sequence[str],
    still_current: Iterable[str] = (),
    date: str = "",
) -> None:
    """Fold one session's statements into the page.

    ``still_current`` lists statements of the same session that are part of this revision
    but not written now (already applied, or held back), so they are not demoted.
    """

    key = source_key(evidence)
    _merge_source(page, Source(key=key, refs=list(evidence), date=date))
    new = [Statement(text=text, sources=[key]) for text in _unique(" ".join(text.split()) for text in texts)]
    kept_texts = {_comparable(text) for text in still_current}
    kept: list[Statement] = []
    demoted: list[Statement] = []
    for statement in page.current:
        match = next((item for item in new if same_statement(item.text, statement.text)), None)
        if match is not None:
            match.sources = _unique([*statement.sources, *match.sources])
        elif key not in statement.sources or _comparable(statement.text) in kept_texts:
            kept.append(statement)
        elif len(statement.sources) > 1:  # another session still supports it
            statement.sources.remove(key)
            kept.append(statement)
        else:
            demoted.append(statement)
    page.current = [*new, *kept]
    page.earlier = [*demoted, *page.earlier]
    _drop_covered_notes(page)


def same_statement(left: str, right: str) -> bool:
    a, b = _comparable(left), _comparable(right)
    if a == b:
        return True
    return _NUMBER.findall(a) == _NUMBER.findall(b) and _similarity(a, b) >= _SAME_STATEMENT


def render_page_body(page: WikiPageBody, *, language: str) -> str:
    names = HEADINGS.get(language, HEADINGS["en"])
    used = {key for statement in [*page.current, *page.earlier] for key in statement.sources}
    sources = [source for source in page.sources if source.key in used]
    number = {source.key: index for index, source in enumerate(sources, start=1)}

    def bullet(statement: Statement) -> str:
        marks = "".join(f"[^{number[key]}]" for key in statement.sources if key in number)
        return f"- {statement.text}{marks}"

    parts: list[list[str]] = [page.preamble]
    if page.current or page.prose:
        bullets = [bullet(statement) for statement in page.current]
        gap = [""] if page.prose and bullets else []
        parts.append([f"## {names['current']}", "", *page.prose, *gap, *bullets])
    if page.earlier:
        count = len(page.earlier)
        title = f"지난 내용 {count}건" if language == "ko" else f"{count} superseded statements"
        notes = [f"> {line}" for statement in page.earlier for line in bullet(statement).splitlines()]
        parts.append([f"## {names['earlier']}", "", f"> [!note]- {title}", *notes])
    if page.other:
        parts.append(page.other)
    if page.related:
        parts.append([f"## {names['related']}", "", *page.related])
    if sources or page.source_notes:
        notes = [_render_footnote(number[source.key], source) for source in sources]
        gap = [""] if page.source_notes and notes else []
        parts.append([f"## {names['sources']}", "", *page.source_notes, *gap, *notes])
    rendered = ["\n".join(part).strip("\n") for part in parts]
    return "\n\n".join(part for part in rendered if part.strip()) + "\n"


def mentioned_pages(texts: Iterable[str], pages: Iterable[str], *, exclude: str) -> list[str]:
    """Pages whose name appears in the text; a longer name wins over one it contains."""

    haystack = "\n".join(texts).casefold()
    found: list[str] = []
    for name in sorted(set(pages), key=lambda item: (-len(item), item)):
        folded = name.casefold()
        if len(folded) < 3 or folded == exclude.casefold():
            continue
        # Korean particles attach directly to a name, so only Latin letters and digits bound it.
        pattern = rf"(?<![0-9a-z_]){re.escape(folded)}(?![0-9a-z_])"
        if re.search(pattern, haystack):
            found.append(name)
            haystack = re.sub(pattern, " ", haystack)
    return sorted(found)


def lead_quote(preamble: Sequence[str]) -> str:
    lines = [line for line in preamble if line.strip()]
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    if lines and lines[0].startswith("> ") and not lines[0].startswith("> [!"):
        return lines[0][2:].strip()
    return ""


def set_lead_quote(page: WikiPageBody, definition: str) -> None:
    """Add a one-line definition under the title; an existing one is kept."""

    if lead_quote(page.preamble):
        return
    title = next((index for index, line in enumerate(page.preamble) if line.startswith("# ")), -1)
    rest = page.preamble[title + 1 :]
    while rest and not rest[0].strip():
        rest.pop(0)
    gap = [""] if title >= 0 else []
    page.preamble = [*page.preamble[: title + 1], *gap, f"> {' '.join(definition.split())}", "", *rest]


def page_summary(markdown: str) -> str:
    """Short plain text that says what the page is about, for the index."""

    _frontmatter, body = split_frontmatter(markdown)
    text = " ".join(parse_page_body(body).summary.split())
    return text if len(text) <= _SUMMARY_CHARS else text[: _SUMMARY_CHARS - 1].rstrip() + "…"


def split_frontmatter(markdown: str) -> tuple[str, str]:
    """(frontmatter including both fences, body); the frontmatter is empty when there is none."""

    if markdown.startswith("---\n"):
        end = markdown.find("\n---\n", 3)
        if end != -1:
            return markdown[: end + 5], markdown[end + 5 :]
    return "", markdown


def rewrite_page_body(markdown: str, *, language: str, edit: Callable[[WikiPageBody], None] | None = None) -> str:
    frontmatter, body = split_frontmatter(markdown)
    page = parse_page_body(body)
    if edit is not None:
        edit(page)
    return frontmatter + render_page_body(page, language=language)


def _sections(body: str) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = [("", [])]
    fenced = False
    for line in body.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        if line.startswith("## ") and not fenced:
            sections.append((line, []))
        else:
            sections[-1][1].append(line)
    return sections


def _statements(lines: Sequence[str]) -> tuple[list[Statement], list[str]]:
    """Top-level bullets (with their indented lines) and everything else."""

    statements: list[Statement] = []
    prose: list[str] = []
    in_bullet = False
    for line in lines:
        if line.startswith("- "):
            statements.append(Statement(text=line[2:].strip()))
            in_bullet = True
        elif in_bullet and line.startswith((" ", "\t")) and line.strip():
            statements[-1].text += "\n" + line
        else:
            in_bullet = in_bullet and not line.strip()
            if line.strip() or (prose and prose[-1].strip()):
                prose.append(line)
    while prose and not prose[-1].strip():
        prose.pop()
    return statements, prose


def _pop_labels(statement: Statement) -> list[str]:
    match = _TRAILING_FOOTNOTES.search(statement.text)
    if match is None:
        return []
    statement.text = statement.text[: match.start()]
    return re.findall(r"\d+", match.group(0))


def _parse_footnote(text: str) -> Source | None:
    refs = re.findall(r"`([^`]+)`", text)
    if not any(ref.startswith("packet:") or "session:" in ref or ref.startswith("codex-thread:") for ref in refs):
        return None
    date = re.match(r"\d{4}-\d{2}-\d{2}", text)
    return Source(key=source_key(refs), refs=refs, date=date.group(0) if date else "")


def _render_footnote(number: int, source: Source) -> str:
    # Claim ids and message numbers stay in the frontmatter `sources`; here they are only noise.
    refs = _unique(ref.split("#", 1)[0] for ref in source.refs if not ref.startswith("claim:"))
    shown = " · ".join(f"`{ref}`" for ref in refs or [f"packet:{source.key}"])
    return f"[^{number}]: {source.date + ' · ' if source.date else ''}{shown}"


def _merge_source(page: WikiPageBody, source: Source) -> None:
    for existing in page.sources:
        if existing.key == source.key:
            existing.refs = _unique([*source.refs, *existing.refs])
            existing.date = source.date or existing.date
            return
    page.sources.append(source)


def _drop_covered_notes(page: WikiPageBody) -> None:
    kept: list[Statement] = []
    for note in page.earlier:
        if not any(_covers(other.text, note.text) for other in [*page.current, *kept]):
            kept.append(note)
    page.earlier = kept


def _covers(text: str, note: str) -> bool:
    a, b = _comparable(text), _comparable(note)
    if not set(_NUMBER.findall(b)) <= set(_NUMBER.findall(a)):
        return False
    return a == b or _similarity(a, b) >= _COVERED_STATEMENT


def _comparable(text: str) -> str:
    return " ".join(re.sub(r"[`*\"'“”‘’]", "", text).casefold().split())


def _similarity(left: str, right: str) -> float:
    a = {left[index : index + 3] for index in range(len(left) - 2)}
    b = {right[index : index + 3] for index in range(len(right) - 2)}
    return len(a & b) / len(a | b) if a and b else 0.0


def _unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))
