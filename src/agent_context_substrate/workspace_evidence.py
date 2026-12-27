"""Recognize a project name or explicitly filter by the recorded workspace.

A name in a question is a relevance hint only. A filter compares full paths
in memory without persisting them. Neither grants filesystem access.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path, PurePath
import re
import unicodedata

from .retrieval_ids import decode_hit_id, encode_hit_id
from .retrieval_types import RetrievalHit
from .safe_paths import recorded_workspace_path


MAX_HINT_SESSIONS = 64


class WorkspaceFilter:
    """Exact directory recorded by the source. Never open or resolve the supplied path."""

    def __init__(self, workspace: str | PurePath) -> None:
        target = recorded_workspace_path(str(workspace) if isinstance(workspace, PurePath) else workspace)
        if not target or not target.name:
            raise ValueError("--workspace requires an absolute working directory below the filesystem root")
        self._target = target

    def matches_header(self, session: str, header: object) -> bool:
        return bool(
            session and isinstance(header, dict) and header.get("id") == session
            and recorded_workspace_path(header.get("cwd")) == self._target
        )

    def matches(self, session: str, raw_path: Path) -> bool:
        from .session_start import _read_session_header

        return self.matches_header(session, _read_session_header(raw_path))

    @property
    def label_key(self) -> str:
        return workspace_key(str(self._target))

    def bind_hits(self, hits: list[RetrievalHit]) -> list[RetrievalHit]:
        """Require a fresh workspace check when opening these IDs. Never serialize the path."""
        return [
            replace(hit, hit_id=encode_hit_id({**decode_hit_id(hit.hit_id), "workspace_required": True}))
            for hit in hits
        ]


_GENERIC = frozenset("""
    app apps bin build code codex data desktop dev development docs documents downloads
    example examples files git home index lib local main master new output package packages
    project projects public repo repos root sample scripts server source sources src staging
    temp test tests tmp tools user users web work working workspace workspaces www
    current today yesterday latest report release update default client service
    개발 작업 임시 테스트 프로젝트 문서 사용자 바탕화면
""".split())
_WORD = re.compile(r"[a-zA-Z0-9]+(?:[-_][a-zA-Z0-9]+)*|[가-힣]+")
_PARTICLE = re.compile(r"(?<=[가-힣])(?:에서는|에서|으로|에는|[을를은는이가와과의에])$")
_SEPARATORS = re.compile(r"[-_ ]+")


def _key(label: str) -> str:
    name = _SEPARATORS.sub("-", label.casefold())
    if not 3 <= len(name) <= 96 or name in _GENERIC or name.isdecimal():
        return ""
    return sha256(("acs-workspace-v1/" + name).encode()).hexdigest()


def workspace_key(cwd: object) -> str:
    """Parse foreign paths lexically. Never resolve a recorded directory."""
    path = recorded_workspace_path(cwd)
    if not path or not path.name:
        return ""
    name = unicodedata.normalize("NFKC", path.name)
    if not re.fullmatch(r"[a-zA-Z0-9가-힣]+(?:[ _-][a-zA-Z0-9가-힣]+)*", name):
        return ""
    return _key(name)


def workspace_labels(query: str) -> dict[str, str]:
    """Map possible exact matches to text the caller already supplied."""
    text = unicodedata.normalize("NFKC", query[:2048])
    words = list(_WORD.finditer(text))[:64]
    labels = {}
    for i, end in enumerate(words):
        stop = _PARTICLE.search(end.group())
        trimmed = end.start() + stop.start() if stop else end.end()
        for j in range(i, max(-1, i - 3), -1):
            if j < i and text[words[j].end():words[j + 1].start()] != " ":
                break
            phrase = text[words[j].start():end.end()]
            for label in ((phrase, text[words[j].start():trimmed]) if stop else (phrase,)):
                if key := _key(label):
                    labels.setdefault(key, label)
    return labels


def bilingual_name(query: str, subject: re.Pattern[str] | None) -> tuple[str, str] | None:
    """Recognize a single Korean name in an English question.

    A foreign product name is not an alias unless the user explicitly
    paired it with the Korean name. Never shorten the name of a folder.
    """
    names = re.findall(r"[가-힣]+", query)
    if (len(names) != 1 or not _key(names[0]) or len(re.findall(r"\b[A-Za-z]{3,}\b", query)) < 4
            or not re.search(r"(?:^|[\s(])" + names[0] + r"(?=$|[\s,?!)]|\.(?:\s|$))", query)
            or re.search(r"(?<!\w)([\x60\"'])[^\"'\x60]*" + names[0] + r"[^\"'\x60]*\1(?!\w)", query)):
        return None
    alias = names[0]
    if subject:
        match = subject.search(query)
        if not match or not re.match(r"\s*\(\s*" + alias + r"\s*\)", query[match.end():]):
            return None
        return alias, match.group()
    return alias, alias


def heading_name(query: str) -> tuple[str, str] | None:
    """A possible Korean title prefix, pending verification in distinct headers."""
    if re.search(r"[A-Za-z0-9/\\\x60]", query) or not (start := re.match(r"([가-힣]{3,12})\s+", query)):
        return None
    label = start[1]
    if not _key(label) or _PARTICLE.search(label) or label.endswith(("했던", "하는", "하게", "했던지", "했을")):
        return None
    return label, label


_PRODUCT = re.compile(
    r"(?:^|[.?!\n]\s*)([가-힣A-Za-z][가-힣A-Za-z0-9_-]{1,})\s+"
    r"(?:프로그램|프로젝트|서비스|제품|도구|앱|시스템|클라이언트|서버|패키지)"
)


def names_other_product(name: tuple[str, str], text: str) -> bool:
    allowed = {_SEPARATORS.sub("-", item.casefold()) for item in name}
    return any(_SEPARATORS.sub("-", match[1].casefold()) not in allowed for match in _PRODUCT.finditer(text.strip()))


def switched_product(label: str, text: str, request: str) -> bool:
    """An earlier mention cannot identify a new turn naming a different product."""
    for value in (text, request):
        match = _PRODUCT.match(value.strip())
        if (not match or not match[1][0].isupper() or match[1].casefold() == label.casefold()
                or match[1].casefold() in _COMMON_NAMES):
            continue
        # The same turn may explicitly discuss the requested symbol in an
        # application. A longer, hyphenated sibling is not a direct mention.
        exact = re.compile(r"(?<![a-z0-9_-])" + re.escape(label) + r"(?![a-z0-9_-])", re.I)
        return not exact.search(text) and not exact.search(request)
    return False


class WorkspaceHints:
    """Short-lived, checked folder context. Never serialize this in a hit."""

    def __init__(self, folder: PurePath, labels: dict[str, str]) -> None:
        self.scope = WorkspaceFilter(folder)
        self.labels = labels
        self.full_name = unicodedata.normalize("NFKC", folder.name)


def title_workspace_hints(
    name: tuple[str, str], exports: dict[str, Path], retired: set[str], *, supports_title: Callable[[str], frozenset],
    within: WorkspaceFilter | None = None, check_answer_shape: bool = False,
) -> WorkspaceHints | None:
    """Recognize a recurring localized title in one verified workspace only.

    This is a per-query fallback for small collections. Read just the same
    bounded headers used to verify revisions. Never store a local path or
    carry the label over to a different checkout with the same basename.
    """
    from .session_start import _read_session_header

    if len(exports) > MAX_HINT_SESSIONS:
        return None
    alias, label = name
    keys = {_key(alias), _key(label)}
    folders: dict[str, PurePath] = {}
    matches: dict[PurePath, set[str]] = {}
    for session, path in exports.items():
        header = _read_session_header(path)
        if header.get("id") != session or (within and not within.matches_header(session, header)):
            continue
        cwd = recorded_workspace_path(header.get("cwd"))
        if not cwd or not cwd.name:
            continue
        # An exact match is handled by the normal path. In particular,
        # never reinterpret a name that already identifies another project.
        if workspace_key(str(cwd)) in keys:
            return None
        title = header.get("title")
        if not isinstance(title, str) or names_other_product(name, title):
            continue
        if title.strip().startswith(alias + " "):
            titles = matches.setdefault(cwd, set())
            if session not in retired:
                titles.add(" ".join(title.split()))
        # A structured reply has its own strict field checks. Its title
        # may be in either language or describe a different handoff step.
        elif not check_answer_shape and not supports_title(title):
            continue
        if session not in retired:
            folders[session] = cwd
    if len(matches) != 1:
        return None
    folder, titles = next(iter(matches.items()))
    if len(titles) < 2:
        return None
    return WorkspaceHints(folder, {session: label for session, cwd in folders.items() if cwd == folder})


_COMMON_NAMES = frozenset("""
    android apple archive chrome client cloud config database debug delta desktop docker documents
    download editor email engine error file files folder frontend github google install java javascript
    linux local macos microsoft mobile model node notes office online openai package plugin python
    release remote report restart result runtime sample script search setup shell software source
    status store support system task terminal thread today tools ubuntu version weekly windows
""".split())


def short_project_name(query: str, subject: re.Pattern[str] | None) -> str:
    """A single named product in prose, never a fragment of a path, literal or symbol."""
    match = subject.search(query) if subject else None
    if not match or not re.fullmatch(r"[A-Z][A-Za-z0-9]{3,47}", label := match.group()):
        return ""
    if label.isupper() or not _key(label) or label.casefold() in _COMMON_NAMES:
        return ""
    before, after = query[:match.start()], query[match.end():]
    if (before and not before[-1].isspace()) or re.match(r"""[./\\_:~@#\x60'"’”-]""", after):
        return ""
    if re.match(r"[가-힣]", after) and not re.match(r"(?:에서는|에서|으로|에는|[을를은는이가와과의에])(?=\s|$)", after):
        return ""
    return label


def short_workspace_hints(
    label: str, exports: dict[str, Path], retired: set[str], *, within: WorkspaceFilter | None = None,
    direct_session: str | None = None,
) -> WorkspaceHints | None:
    """Accept a complete first word only when multiple sessions corroborate one folder.

    Check the entire small collection before making an inference. A second
    checkout or an explicit title in another project makes a short name
    ambiguous. Never use session IDs, parent folders or arbitrary prefixes.
    """
    from .session_start import _read_session_header

    if not label or not 2 <= len(exports) <= MAX_HINT_SESSIONS:
        return None
    if direct_session is not None:
        if direct_session not in exports or direct_session in retired:
            return None
        exports = {direct_session: exports[direct_session], **exports}
    mentioned = re.compile(r"(?<![a-z0-9])" + re.escape(label) + r"(?![a-z0-9])", re.I)
    folders: dict[PurePath, dict[str, str]] = {}
    for session, path in exports.items():
        header = _read_session_header(path)
        if header.get("id") != session or (within and not within.matches_header(session, header)):
            if session == direct_session:
                return None
            continue
        cwd = recorded_workspace_path(header.get("cwd"))
        name = unicodedata.normalize("NFKC", cwd.name) if cwd else ""
        parts = _SEPARATORS.split(name.casefold())
        title = header.get("title")
        if parts[0] != label.casefold():
            if session == direct_session or (isinstance(title, str) and mentioned.search(title)):
                return None
            continue
        if not cwd or len(parts) < 2 or not workspace_key(str(cwd)):
            return None
        sessions = folders.setdefault(cwd, {})
        if len(folders) > 1:
            return None
        # A partial withdrawal cannot make a second checkout disappear.
        # Never use a withdrawn session to establish a positive association.
        if session not in retired and (not isinstance(title, str) or not names_other_product((label, name), title)):
            sessions[session] = label
    if not folders:
        return None
    folder, sessions = next(iter(folders.items()))
    return WorkspaceHints(folder, sessions) if len(sessions) >= 2 else None


class RevisionGroups:
    """Compare the complete, verified cwd in memory for one search only.

    The portable packet's basename hash is deliberately not used here.
    Missing, ambiguous and archived-but-unreadable sources stay independent.
    Nothing derived from a full path is attached to a search result.
    """

    def __init__(self, root: Path, sessions: dict[str, str] | None = None) -> None:
        self.root = root
        self.sessions = sessions
        self._exports: dict[str, Path] | None = None
        self._groups: dict[object, int] = {}
        self._source_group: dict[str, int | None] = {}

    def bind_exports(self, exports: dict[str, Path]) -> None:
        """Reuse the paths just validated by finalized_exports for this search."""
        self._exports = exports

    def note_missing_cwd(self, sources: set[str]) -> None:
        self._source_group.update(dict.fromkeys(sources))

    def group(self, source: str) -> int | None:
        if source in self._source_group:
            return self._source_group[source]
        from .session_start import _read_session_header
        from .wiki_evidence import finalized_exports

        if self._exports is None:
            self._exports = {session: path for session, path, _, _ in finalized_exports(self.root)}
        session = self.sessions.get(source) if self.sessions is not None else source
        header = _read_session_header(self._exports.get(session)) if session else {}
        cwd = header.get("cwd")
        if session and header.get("id") == session and cwd in (None, ""):
            self._source_group[source] = None  # Verified legacy source with no recorded cwd.
            return None
        key: object = ("unverified", source)
        if session and header.get("id") == session:
            path = recorded_workspace_path(cwd)
            if path and path.name:
                key = path
        group = self._groups.setdefault(key, len(self._groups))
        self._source_group[source] = group
        return group
