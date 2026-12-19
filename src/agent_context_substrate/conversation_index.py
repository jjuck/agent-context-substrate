"""Full-text search over the original Codex, Claude Code and Hermes conversations.

Summaries keep only part of a conversation, so many answers exist only in the raw
export. ``data/index/conversations.sqlite`` holds what the person and the agent said
(no tool output or injected context) in passages of about a screen, each with the
request it answers. It is derived data: every search first brings it up to date, reading
only exports that changed. It stays on this machine, and results mask secrets.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
import contextlib
import hashlib
import json
import re
import sqlite3

from .artifact_archive import archive_path_for, read_artifact_text
from .llm_runtime import LLMInputSafetyOptions, sanitize_llm_text
from .retrieval_ids import encode_hit_id
from .retrieval_scoring import make_snippet
from .retrieval_types import RetrievalHit
from .search_index import RRF_K, fts5_trigram_available
from .wiki_evidence import Message, finalized_sessions, read_talk

SCHEMA_VERSION = 1
PASSAGE_CHARS = 1_200
REQUEST_CHARS = 300
CANDIDATES = 60
MAX_PER_SESSION = 2
# Passages shown on each side of an opened one.
NEIGHBOURS = 2
_LOCK_TIMEOUT_SECONDS = 10
# The reader is the person's own agent on this machine, so paths and code stay; secrets do not.
_SAFETY = LLMInputSafetyOptions(path_policy="allow", allow_code_snippets=True)
_WORD = re.compile(r"[0-9A-Za-z가-힣\u4e00-\u9fff_]+")
# Endings that attach to a Korean noun; the index matches by prefix, so the stem is enough.
_PARTICLES = tuple(
    sorted(
        (
            "이었지 였지 이랑 랑 에서는 에서 에게 에는 에도 에 으로는 으로 로는 로 까지만 까지 부터 보다 처럼 마다 이라는 라는 "
            "은 는 이 가 을 를 의 와 과 도 만"
        ).split(),
        key=len,
        reverse=True,
    )
)
_STOPWORDS = frozenset(
    "뭐 뭐였지 뭐로 뭐가 무엇 어떤 어떻게 어느 어디 어디에 왜 언제 누가 얼마나 그때 그리고 그거 이거 거 것 게 때 하기로 했지 했어 "
    "있어 있지 나왔었지 거야 해줘 알려줘 the a an is are was were what which how why when where who did do does we to of in on for and or it that".split()
)


@dataclass(frozen=True)
class ConversationIndexStatus:
    sessions: int
    passages: int
    updated: int


def conversation_index_path(project_root: Path | str) -> Path:
    return Path(project_root) / "data" / "index" / "conversations.sqlite"


def refresh_conversation_index(project_root: Path | str) -> ConversationIndexStatus:
    """Index new and changed exports and drop removed ones."""

    project_root = Path(project_root)
    path = conversation_index_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    wanted = {
        session: (raw_path, date, _stamp(raw_path)) for session, raw_path, date in finalized_sessions(project_root)
    }
    with contextlib.closing(sqlite3.connect(path, timeout=_LOCK_TIMEOUT_SECONDS, isolation_level=None)) as db:
        known = _known_sessions(db)
        changed = [session for session, (_, _, stamp) in wanted.items() if known.get(session) != stamp]
        removed = known.keys() - wanted.keys()
        if changed or removed or not known:
            db.execute("BEGIN IMMEDIATE")
            try:
                known = _ensure_schema(db)  # another process may have finished the same work while we waited
                for session in known.keys() - wanted.keys():
                    _delete_session(db, session)
                for session, (raw_path, date, stamp) in wanted.items():
                    if known.get(session) != stamp:
                        _delete_session(db, session)
                        _insert_session(db, session, raw_path, date, stamp)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        passages = db.execute("SELECT count(*) FROM passages").fetchone()[0]
    return ConversationIndexStatus(sessions=len(wanted), passages=passages, updated=len(changed))


def search_conversations(query: str, *, project_root: Path | str, limit: int = 5) -> list[RetrievalHit]:
    """Best passages for a question; at most two per conversation, forks of one counted once."""

    terms = query_terms(query)
    path = conversation_index_path(project_root)
    if not terms or not fts5_trigram_available():
        return []
    try:
        refresh_conversation_index(project_root)
    except sqlite3.OperationalError:  # another process is updating it: search what is there
        pass
    except sqlite3.DatabaseError:  # damaged; it only holds copies
        path.unlink()
        refresh_conversation_index(project_root)
    with contextlib.closing(_connect_read_only(path)) as db:
        if not _known_sessions(db):
            return []
        rows = _ranked_rows(db, terms)
    hits: list[RetrievalHit] = []
    seen_text: set[str] = set()
    per_session: dict[str, int] = {}
    for score, session, position, title, date, role, request, body in rows:
        digest = hashlib.sha256(" ".join(body.split()).encode("utf-8")).hexdigest()
        if digest in seen_text or per_session.get(session, 0) >= MAX_PER_SESSION:
            continue
        seen_text.add(digest)
        per_session[session] = per_session.get(session, 0) + 1
        hits.append(_hit(score, session, position, _mask(title), date, role, body, terms))
        if len(hits) >= limit:
            break
    return hits


def open_passage(reference: str, *, project_root: Path | str) -> str:
    """``SESSION#POSITION``: the passage with its request and the passages around it."""

    session, _, number = reference.partition("#")
    if not session or not number.isdigit():
        raise ValueError(f"Expected SESSION#NUMBER, got {reference!r}")
    position = int(number)
    path = conversation_index_path(project_root)
    rows: list[tuple] = []
    if path.exists():
        with contextlib.closing(_connect_read_only(path)) as db:
            rows = db.execute(
                "SELECT position, date, role, request, body, title FROM passages "
                "WHERE session = ? AND position BETWEEN ? AND ? ORDER BY position",
                (session, position - NEIGHBOURS, position + NEIGHBOURS),
            ).fetchall()
    if not any(row[0] == position for row in rows):
        raise ValueError(f"No passage {reference}; search again")
    lines = [f"# {rows[0][5]} ({session})"]
    if rows[0][3]:
        lines.append(f"Request: {rows[0][3]}")
    for number_found, date, role, _request, body, _title in rows:
        lines.append(f"\n[{date} {role}{' <- match' if number_found == position else ''}]\n{body}")
    return _mask("\n".join(lines))


def query_terms(query: str) -> list[str]:
    """Words of a question without question words; Korean nouns also without their particle."""

    terms: list[str] = []
    for word in _WORD.findall(query.lower()):
        if word in _STOPWORDS:
            continue
        particle = next((p for p in _PARTICLES if word.endswith(p) and len(word) - len(p) >= 2), "")
        stem = word[: len(word) - len(particle)] if particle else word
        if (len(stem) > 1 or stem.isdigit()) and stem not in _STOPWORDS and stem not in terms:
            terms.append(stem)
    return terms


def _ranked_rows(db: sqlite3.Connection, terms: list[str]) -> list[tuple]:
    """Fuse word and substring rankings, then prefer passages that contain more of the question."""

    scores: dict[int, float] = {}
    # A word prefix finds "로그" in "로그는"; a substring finds it inside "검사로그".
    word = " OR ".join(f'"{term}"*' for term in terms)
    trigram = " OR ".join(f'"{term}"' for term in terms if len(term) >= 3)
    for table, match in (("passage_words", word), ("passage_trigrams", trigram)):
        if not match:
            continue
        rows = db.execute(
            f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY bm25({table}, 1.0, 0.5, 1.0) LIMIT ?",
            (match, CANDIDATES),
        )
        for rank, (rowid,) in enumerate(rows, start=1):
            scores[rowid] = scores.get(rowid, 0.0) + 1.0 / (RRF_K + rank)
    ranked: list[tuple] = []
    for rowid, score in scores.items():
        row = db.execute(
            "SELECT session, position, title, date, role, request, body FROM passages WHERE id = ?", (rowid,)
        ).fetchone()
        body, around = row[6].lower(), f"{row[2]} {row[5]}".lower()
        found = sum(1.0 if term in body else 0.5 if term in around else 0.0 for term in terms)
        if row[4] == "user":  # a repeated question is worth less than its answer
            score *= 0.7
        ranked.append((round(score * (0.5 + found / len(terms)), 6), *row))
    return sorted(ranked, key=lambda row: (-row[0], row[1], row[2]))


def _hit(
    score: float, session: str, position: int, title: str, date: str, role: str, body: str, terms: list[str]
) -> RetrievalHit:
    provenance = [f"conversation:{session}#passage={position}"]
    payload: dict[str, object] = {
        "source_type": "conversation",
        "source_path": f"conversations.sqlite:{session}:{position}",
        "reference": f"{session}#{position}",
        "title": title,
        "provenance": provenance,
    }
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type="conversation",
        source_path=str(payload["source_path"]),
        title=title,
        snippet=f"[{date} {role}] {_mask(best_snippet(body, terms))}",
        score=score,
        provenance=provenance,
    )


def best_snippet(text: str, terms: list[str], *, width: int = 500) -> str:
    """The window that contains the most question words, not just the first one."""

    compact = " ".join(text.split())
    if len(compact) <= width:
        return compact
    lower = compact.lower()
    starts = range(0, len(compact) - width + 50, 50)
    best = max(starts, key=lambda start: (sum(term in lower[start : start + width] for term in terms), -start))
    if not any(term in lower for term in terms):
        return make_snippet(text, terms)
    return f"{'...' if best else ''}{compact[best : best + width]}{'...' if best + width < len(compact) else ''}"


def _insert_session(db: sqlite3.Connection, session: str, raw_path: Path, date: str, stamp: str) -> None:
    talk = read_talk(raw_path, session=session, fallback_date=date)
    title = (_session_title(raw_path) if talk else "") or session
    request = ""
    position = 0
    for message in talk:
        if message.role == "user":
            request = " ".join(message.text.split())[:REQUEST_CHARS]
        for body in split_passages(message):
            cursor = db.execute(
                "INSERT INTO passages(session, position, title, date, role, request, body) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session, position, title, message.date, message.role, request, body),
            )
            for table in ("passage_words", "passage_trigrams"):
                db.execute(
                    f"INSERT INTO {table}(rowid, title, request, body) VALUES (?, ?, ?, ?)",
                    (cursor.lastrowid, title, request, body),
                )
            position += 1
    db.execute("INSERT INTO sessions(session, stamp) VALUES (?, ?)", (session, stamp))


def split_passages(message: Message) -> Iterator[str]:
    """Cut at line ends; a single longer line is cut at the limit."""

    current = ""
    for line in _short_lines(message.text):
        if current and len(current) + len(line) > PASSAGE_CHARS:
            yield current.strip()
            current = ""
        current += line
    if current.strip():
        yield current.strip()


def _short_lines(text: str) -> Iterable[str]:
    for line in text.splitlines(keepends=True):
        for start in range(0, len(line), PASSAGE_CHARS):
            yield line[start : start + PASSAGE_CHARS]


def _delete_session(db: sqlite3.Connection, session: str) -> None:
    for table in ("passage_words", "passage_trigrams"):
        db.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT id FROM passages WHERE session = ?)", (session,))
    db.execute("DELETE FROM passages WHERE session = ?", (session,))
    db.execute("DELETE FROM sessions WHERE session = ?", (session,))


def _known_sessions(db: sqlite3.Connection) -> dict[str, str]:
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        return {}
    return dict(db.execute("SELECT session, stamp FROM sessions"))


def _ensure_schema(db: sqlite3.Connection) -> dict[str, str]:
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        for table in ("passage_words", "passage_trigrams", "passages", "sessions"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute("CREATE TABLE sessions (session TEXT PRIMARY KEY, stamp TEXT NOT NULL)")
        db.execute(
            "CREATE TABLE passages (id INTEGER PRIMARY KEY, session TEXT NOT NULL, position INTEGER NOT NULL, "
            "title TEXT NOT NULL, date TEXT NOT NULL, role TEXT NOT NULL, request TEXT NOT NULL, body TEXT NOT NULL)"
        )
        db.execute("CREATE INDEX passage_position ON passages(session, position)")
        for table, tokenizer in (("passage_words", "unicode61"), ("passage_trigrams", "trigram")):
            db.execute(f"CREATE VIRTUAL TABLE {table} USING fts5(title, request, body, tokenize='{tokenizer}')")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return _known_sessions(db)


def _session_title(raw_path: Path) -> str:
    session = json.loads(read_artifact_text(raw_path)).get("session") or {}
    return " ".join(str(session.get("title") or "").split())[:120]


def _stamp(raw_path: Path) -> str:
    path = raw_path if raw_path.is_file() else archive_path_for(raw_path)
    stat = path.stat()
    # Compressing an export keeps its time, so an archived conversation is not read again.
    return str(stat.st_mtime_ns)


def _mask(text: str) -> str:
    return sanitize_llm_text(text, safety=_SAFETY)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_LOCK_TIMEOUT_SECONDS)
