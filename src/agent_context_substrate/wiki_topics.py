"""Topics that get a compiled wiki page (``<wiki>/_system/topics.json``)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json
import re
from typing import Any


TOPICS_FILE = "_system/topics.json"
DEFAULT_MIN_MENTIONS = 5
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*#^\[\]\x00-\x1f]')


@dataclass(frozen=True)
class WikiTopic:
    page: str
    scope: str
    terms: tuple[str, ...]
    replaces: tuple[str, ...] = ()
    min_mentions: int = DEFAULT_MIN_MENTIONS
    # Sessions run inside the ACS project talk about the wiki itself and would quote its pages back.
    include_acs_sessions: bool = False

    def mentions(self, text: str) -> int:
        folded = text.casefold()
        return sum(folded.count(term.casefold()) for term in self.terms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "scope": self.scope,
            "terms": list(self.terms),
            "replaces": list(self.replaces),
            "min_mentions": self.min_mentions,
            "include_acs_sessions": self.include_acs_sessions,
        }

    @classmethod
    def from_dict(cls, payload: object) -> "WikiTopic":
        if not isinstance(payload, dict):
            raise ValueError("each topic must be an object")
        page = str(payload.get("page") or "").strip()
        scope = " ".join(str(payload.get("scope") or "").split())
        terms = _names(payload.get("terms"))
        replaces = _names(payload.get("replaces"))
        if not page or _UNSAFE_NAME.search(page) or page.startswith(".") or page.endswith("."):
            raise ValueError(f"topic page {page!r} is not a usable page name")
        if page_key(page) in {"index", "log", "schema"}:
            raise ValueError(f"topic page {page!r} is a system page")
        if not scope:
            raise ValueError(f"topic {page!r} needs a scope: one or two sentences on what the page covers")
        if not terms or any(len(term) < 2 for term in terms):
            raise ValueError(f"topic {page!r} needs terms of at least two characters that mark related conversations")
        minimum = payload.get("min_mentions", DEFAULT_MIN_MENTIONS)
        if not isinstance(minimum, int) or isinstance(minimum, bool) or minimum < 1:
            raise ValueError(f"topic {page!r}: min_mentions must be a positive integer")
        return cls(
            page=page,
            scope=scope,
            terms=terms,
            replaces=replaces,
            min_mentions=minimum,
            include_acs_sessions=payload.get("include_acs_sessions") is True,
        )


def load_topics(wiki_root: Path | str) -> list[WikiTopic]:
    path = Path(wiki_root) / TOPICS_FILE
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError(f"{path} must hold a list of topics")
    topics = [WikiTopic.from_dict(item) for item in payload]
    _validate_set(topics)
    return topics


def save_topic(wiki_root: Path | str, topic: WikiTopic) -> Path:
    """Add the topic, or replace the one with the same page name."""

    topics = [item for item in load_topics(wiki_root) if page_key(item.page) != page_key(topic.page)]
    topics.append(WikiTopic.from_dict(topic.to_dict()))
    _validate_set(topics)
    validate_topic_ownership(wiki_root, topic)
    path = Path(wiki_root) / TOPICS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps([item.to_dict() for item in topics], ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
    return path


def topic_page_for(name: str, topics: list[WikiTopic]) -> str | None:
    """The compiled page that covers ``name`` (its own name or a page it replaces)."""

    key = page_key(name)
    for topic in topics:
        if key == page_key(topic.page) or key in {page_key(item) for item in topic.replaces}:
            return topic.page
    return None


def page_key(name: str) -> str:
    return " ".join(re.sub(r"[_-]", " ", name.removesuffix(".md")).casefold().split())


def _names(value: object) -> tuple[str, ...]:
    items = value if isinstance(value, (list, tuple)) else []
    return tuple(dict.fromkeys(text for item in items if (text := str(item).strip())))


def _validate_set(topics: list[WikiTopic]) -> None:
    scopes: dict[str, str] = {}
    for topic in topics:
        scope = " ".join(topic.scope.casefold().split())
        if scope in scopes:
            raise ValueError(f"duplicate topic scope: {scopes[scope]!r} and {topic.page!r}")
        scopes[scope] = topic.page
    owners: dict[str, str] = {}
    for topic in topics:
        for key in {page_key(topic.page), *(page_key(item) for item in topic.replaces)}:
            if key in owners:
                raise ValueError(f"{key!r} belongs to two topics: {owners[key]!r} and {topic.page!r}")
            owners[key] = topic.page


def validate_topic_ownership(wiki_root: Path | str, topic: WikiTopic) -> None:
    """Reject names/aliases shared by unrelated pages before claiming a write route."""
    from .wiki_pages import collect_durable_wiki_pages, frontmatter_fields

    owned = {page_key(topic.page), *(page_key(name) for name in topic.replaces)}
    by_key: dict[str, list[Path]] = {}
    for path in collect_durable_wiki_pages(wiki_root):
        aliases_text = frontmatter_fields(path).get("aliases", "")
        text = path.read_text(encoding="utf-8-sig",errors="replace")
        if text.startswith("---\n"):
            front = text.split("\n---",1)[0]
            block = re.search(r"(?m)^aliases:[ \t]*\n((?:[ \t]*-[ \t]+[^\n]+(?:\n|$))+)",front)
            if block:
                aliases_text = json.dumps([line.strip().removeprefix("-").strip(" \"'") for line in block[1].splitlines()])
        try:
            aliases = json.loads(aliases_text) if aliases_text else []
        except ValueError:
            aliases = [name.strip(" \"'") for name in aliases_text.strip("[]").split(",") if name.strip()]
        if not isinstance(aliases, list):
            aliases = [str(aliases)]
        names = {page_key(path.stem), *(page_key(str(alias)) for alias in aliases)}
        for key in names & owned:
            by_key.setdefault(key, []).append(path)
        if names & owned and page_key(path.stem) not in owned:
            raise ValueError(f"topic alias belongs to unrelated page {path.name!r}; list it under replaces")
    for key, pages in by_key.items():
        if len(pages) > 1:
            raise ValueError(f"duplicate wiki page or alias {key!r}: {', '.join(path.name for path in pages)}")
