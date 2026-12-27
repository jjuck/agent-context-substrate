"""Full-text search over the original Codex, Claude Code and Hermes conversations.

Summaries keep only part of a conversation, so many answers exist only in the raw
export. ``data/index/conversations.sqlite`` holds what the person and the agent said
(no tool output or injected context) in passages of about a screen, each with the
request it answers. It is derived data: every search first brings it up to date, reading
only exports that changed. It stays on this machine, and results mask secrets.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
from itertools import islice
from pathlib import Path
from typing import NamedTuple
import contextlib
import hashlib
import json
import re
import sqlite3

from .artifact_archive import ARCHIVE_READ_ERRORS, open_artifact, read_artifact_text
from .evidence_scope import lettered_locations, target_query
from .knowledge_relevance import KnowledgeQuery, component_questions, merge_question_hits
from .llm_runtime import LLMInputSafetyOptions, sanitize_llm_text
from .paths import HarnessPaths
from .retrieval_ids import encode_hit_id
from .retrieval_scoring import evidence_time, make_snippet
from .retrieval_types import RetrievalHit
from .search_index import RRF_K, fts5_trigram_available
from .setting_revisions import selected_target
from .task_evidence import STATUS_BIT, Observation, passage_mask
from .wiki_evidence import Message, export_stamp, finalized_exports, parse_talk, read_talk_with_header
from .withdrawals import WithdrawnSession, withdrawn_sources
from .workspace_evidence import MAX_HINT_SESSIONS, RevisionGroups, WorkspaceFilter, workspace_key

SCHEMA_VERSION = 17  # Include explicit missing calculations in the derived status mask.
# Existing SESSION#N links count only the first rendering of each message.
# Additional occurrences use a separate numeric range stable across appends.
_REPEATED_POSITION = 1 << 32
PASSAGE_CHARS = 1_200
REQUEST_CHARS = 300
CANDIDATES = 60
MAX_PER_SESSION = 2
_RECENCY_BOOST = {0: 0.12, 1: 0.30}
# Passages shown on each side of an opened one.
NEIGHBOURS = 2
_LOCK_TIMEOUT_SECONDS = 10
# The reader is the person's own agent on this machine, so paths and code stay; secrets do not.
_SAFETY = LLMInputSafetyOptions(path_policy="allow", allow_code_snippets=True)
_WORD = re.compile(r"[0-9A-Za-z가-힣\u4e00-\u9fff_]+")
_STATEMENT = re.compile(r"[;!?\n]+|\.(?=\s|$)")
_SCRIPT_BOUNDARY = re.compile(r"(?<=[가-힣])(?=[A-Za-z])|(?<=[A-Za-z])(?=[가-힣])")
# Endings that attach to a Korean noun; the index matches by prefix, so the stem is enough.
_PARTICLES = tuple(
    sorted(
        (
            "이었지 였지 이랑 랑 에서는 에서 에게 에는 에도 에 으로는 으로 로는 로 까지만 까지 부터 보다 처럼 마다 이라는 라는 "
            "은 는 이 가 을 를 의 와 과 도 만 하고 하면서 하기로 하는지 하는 하려면 하는데 해야"
        ).split(),
        key=len,
        reverse=True,
    )
)
_PARTICLE_ENDING = re.compile(r"(?<=..)(?:" + "|".join(_PARTICLES) + r")$")
_STOPWORDS = frozenset(
    "뭐 뭐였지 뭐로 뭐가 무엇 어떤 어떻게 어느 어디 어디에 왜 언제 누가 얼마나 그때 그리고 그거 이거 거 것 게 때 하기로 했지 했어 "
    "에서 에서는 으로 으로는 랑 이랑 에는 하는 대한 말고 "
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
    root = Path(project_root)
    path = conversation_index_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path, timeout=_LOCK_TIMEOUT_SECONDS, isolation_level=None)) as db:
        sessions, updated = _refresh(db, _exports(root))
        passages = db.execute("SELECT count(*) FROM passages").fetchone()[0]
    return ConversationIndexStatus(sessions=sessions, passages=passages, updated=updated)


def _exports(project_root: Path) -> dict[str, tuple[Path, str, str]]:
    return {
        session: (raw_path, date, stamp) for session, raw_path, date, stamp in finalized_exports(project_root)
    }


def _refresh(db: sqlite3.Connection, wanted: dict[str, tuple[Path, str, str]]) -> tuple[int, int]:
    known = _known_sessions(db)
    changed = any(known.get(session) != stamp for session, (_, _, stamp) in wanted.items())
    updated = 0
    removed = known.keys() - wanted.keys()
    if changed or removed or not known:
        db.execute("BEGIN IMMEDIATE")
        try:
            known = _ensure_schema(db)  # another process may have finished the same work while we waited
            # Repeated prompts and shared prefixes of forked conversations
            # can reuse this scan. The cache never outlives one refresh.
            classify = lru_cache(maxsize=512)(passage_mask)
            for session in known.keys() - wanted.keys():
                _delete_session(db, session)
            for session, (raw_path, date, stamp) in wanted.items():
                if known.get(session) == stamp:
                    continue
                if _update_session(db, session, raw_path, date, stamp, classify, existing=session in known):
                    updated += 1
                    if known:
                        _index_passages(db, session)
            # During a rebuild, stream each FTS index in rowid order only
            # once. Keep the passages and both indexes in one transaction.
            if updated and not known:
                _index_passages(db)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return len(wanted), updated


def _snapshot(
    db: sqlite3.Connection, wanted: dict[str, tuple[Path, str, str]],
) -> list[tuple[str, str, int]] | None:
    """Pin one read transaction and verify every source before using its text."""
    db.execute("BEGIN")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        return None
    sessions = []
    for session, stamp, key, missing in db.execute("SELECT session, stamp, workspace_key, missing_cwd FROM sessions"):
        entry = wanted.get(session)
        if entry is None or entry[2] != stamp:
            return None
        sessions.append((session, key, missing))
    return sessions if len(sessions) == len(wanted) else None


def _search_connection(
    root: Path, wanted: dict[str, tuple[Path, str, str]],
) -> tuple[sqlite3.Connection, list[tuple[str, str, int]] | None]:
    """Read an up-to-date index once. Never search a stale read-only fallback."""
    path = conversation_index_path(root)
    if not path.parent.is_dir():
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        db = sqlite3.connect(path, timeout=_LOCK_TIMEOUT_SECONDS, isolation_level=None)
        try:
            sessions = _snapshot(db, wanted)
            if sessions is None:
                db.execute("ROLLBACK")
                _refresh(db, wanted)
                sessions = _snapshot(db, wanted)
            db.execute("PRAGMA query_only=ON")
            return db, sessions
        except BaseException:
            db.close()
            raise
    except sqlite3.OperationalError:  # Another process may be updating it.
        pass
    except sqlite3.DatabaseError as exc:
        # Never delete a readable index for an unrelated SQLite failure.
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise
        path.unlink()
        refresh_conversation_index(root)
    db = _connect_read_only(path)
    try:
        return db, _snapshot(db, wanted)
    except BaseException:
        db.close()
        raise


def _ledger_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def search_conversations(
    query: str, *, project_root: Path | str, limit: int = 5, include_history: bool = False,
    per_session: int | None = None, as_of: str | None = None, workspace: str | Path | None = None,
) -> list[RetrievalHit]:
    """Best passages for a question; two per conversation by default, counting forks once."""

    per_session = MAX_PER_SESSION if per_session is None else per_session
    if per_session < 1:
        raise ValueError("per_session must be positive")
    workspace_filter = WorkspaceFilter(workspace) if workspace is not None else None
    terms = query_terms(query)
    if limit <= 0 or not terms or not fts5_trigram_available():
        return []
    root = Path(project_root)
    ledger = root / "data" / "index" / "session_ledger.json"
    generation = _ledger_identity(ledger)
    wanted = _exports(root)
    try:
        connection, sessions = _search_connection(root, wanted)
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return []
        raise
    selected_digests = {}
    with contextlib.closing(connection) as db:
        if sessions and workspace_filter is not None:
            sessions = [row for row in sessions if workspace_filter.matches(row[0], wanted[row[0]][0])]
            allowed_sessions = {session for session, _, _ in sessions}
            # The current snapshot is read-only. Keep scoped membership in
            # this connection without changing the global index or schema.
            db.create_function("acs_workspace_session", 1, allowed_sessions.__contains__, deterministic=True)
        if not sessions:
            return []
        groups = RevisionGroups(root)
        groups.bind_exports({sid: entry[0] for sid, entry in wanted.items()})
        intent = KnowledgeQuery.parse(query, include_history=include_history)
        labels = {}
        without_cwd = set()
        for session, key, missing in sessions:
            if key and key in intent.workspaces:
                labels[session] = intent.workspaces[key]
            if missing:
                without_cwd.add(session)
        retired = {} if include_history else withdrawn_sources(HarnessPaths(project_root=root), as_of=as_of)
        verified = workspace_filter
        if (not labels and not (as_of or include_history) and len(without_cwd) + 2 <= len(sessions)
                and (intent.localized_project or intent.short_name)):
            # A symbol can look like a short project name. Its first explicit
            # mention can disprove the guess without opening every export.
            # Positive guesses still need the full checkout and mention checks.
            direct = None
            if intent.short_name and workspace_filter is None and 2 <= len(sessions) <= MAX_HINT_SESSIONS:
                direct = next(_subject_mentions(db, intent, intent.short_name), None)
            inferred, hints = intent.infer_workspace(
                {sid: wanted[sid][0] for sid, _, _ in sessions}, set(retired), workspace_filter,
                direct_session=direct,
            )
            if (inferred.inferred_name and workspace_filter is None and len(sessions) > len(hints.labels)
                    and any(_subject_mentions(db, inferred, inferred.inferred_name, exclude=hints.labels))):
                hints = None
            if hints:
                intent = inferred
                verified = hints.scope
                labels = hints.labels
        questions = ((query, intent),) if include_history or as_of else component_questions(query, intent)
        groups.note_missing_cwd(without_cwd)
        rankings = []
        selected: set[str] = set()
        for question, part in questions:
            part_terms = query_terms(question) if question != query else terms
            if not part_terms:
                continue
            if labels:
                part = part.in_workspace(set(labels.values()))
            workspaces = {session: label for session, label in labels.items()
                          if part.signals.subject and part.signals.subject.fullmatch(label)}
            rows = _ranked_rows(db, part_terms, -1 if include_history else part.temporal, part,
                                include_history=include_history, per_session=per_session, retired=retired,
                                workspaces=workspaces, groups=groups, workspace_scoped=workspace_filter is not None)
            rankings.append(_select_hits(db, rows, part, part_terms, limit, per_session, selected))
        if verified is not None:
            for session in selected:
                stored = db.execute("SELECT source_digest FROM sessions WHERE session=?", (session,)).fetchone()
                if stored is None:
                    return []
                selected_digests[session] = stored[0]
    # SQLite pins its own rows, not the files. In particular a writer may
    # have replaced a source while we waited to refresh the index.
    for session in selected:
        path, _, stamp = wanted[session]
        if ((verified is not None
             and not _matches_scoped_export(verified, session, path, selected_digests[session]))
                or export_stamp(path) != stamp):
            return []
    if generation is None or _ledger_identity(ledger) != generation:
        return []
    result = merge_question_hits(rankings, limit=limit, per_session=per_session)
    return workspace_filter.bind_hits(result) if workspace_filter is not None else result


def _subject_mentions(
    db: sqlite3.Connection, intent: KnowledgeQuery, name: str, *, exclude: Iterable[str] = (),
) -> Iterator[str]:
    """Prefer explicit product mentions outside a proposed shorthand folder.

    A phrase match is only a prefilter. A longer product sharing the same
    letters is not itself an explicit mention. This check can only veto a
    hint, never authorize a passage or bypass the normal withdrawal checks.
    """
    subject = intent.signals.subject
    omitted = tuple(exclude)
    outside = " AND p.session NOT IN (" + ",".join("?" for _ in omitted) + ")" if omitted else ""
    rows = db.execute(
        "SELECT p.session, p.request, p.body FROM passage_trigrams f JOIN passages p ON p.id=f.rowid "
        "WHERE passage_trigrams MATCH ?" + outside, (f'"{name}"', *omitted),
    )
    for sid, request, body in rows:
        if subject.search(request) or subject.search(body):
            yield sid


def _matches_scoped_export(workspace: WorkspaceFilter, session: str, path: Path, digest: bytes) -> bool:
    """Check the current header and transcript against the same indexed export."""
    try:
        with open_artifact(path) as stream:
            source = stream.read()
        if hashlib.sha256(source).digest() != digest:
            return False
        payload = json.loads(source.decode("utf-8"))
    except (*ARCHIVE_READ_ERRORS, ValueError):
        return False
    header = payload.get("session") if isinstance(payload, dict) else None
    return isinstance(header, dict) and workspace.matches_header(session, header)


def _passage_digest(row: tuple) -> str:
    """Bind an encoded result to the original answer and the question it followed."""
    return hashlib.sha256(json.dumps(row, ensure_ascii=False).encode()).hexdigest()


def _indexed_source(db: sqlite3.Connection, session: str, position: int) -> tuple | None:
    return db.execute(
        "SELECT role, request, body, message_id, request_id FROM passages WHERE session=? AND position=?",
        (session, position),
    ).fetchone()


def _select_hits(db, rows, intent, terms, limit, per_session, selected: set[str]) -> list[RetrievalHit]:
    hits: list[RetrievalHit] = []
    seen_text: set[tuple[str, str, str]] = set()
    counts: dict[str, int] = {}
    for score, session, position, title, date, role, request, body in rows:
        if counts.get(session, 0) >= per_session:
            continue
        rendering = role, request, " ".join(body.split())
        if rendering in seen_text:
            continue
        seen_text.add(rendering)
        counts[session] = counts.get(session, 0) + 1
        clause = intent.answer_clause(body)
        preview = intent.count_preview(body, clause) if intent.signals.precise_answer(clause) else body
        source = _indexed_source(db, session, position)
        if source is None:
            continue
        if role == "assistant" and source[1] == request and intent.asks_for_record:
            preview = intent.record_preview(preview, source[2])
        selected.add(session)
        hits.append(_hit(score, session, position, _mask(intent.scope.preview_title(title, preview)), date, role,
                         preview, terms, preferred=clause, passage_digest=_passage_digest(source)))
        if len(hits) >= limit:
            break
    return hits


def open_passage(
    reference: str, *, project_root: Path | str, include_history: bool = False, cached_title: str = "",
    passage_digest: str = "", workspace: str | Path | None = None,
) -> str:
    """``SESSION#POSITION``: the passage with its request and the passages around it."""
    content, _ = open_passage_with_address(
        reference, project_root=project_root, include_history=include_history, cached_title=cached_title,
        passage_digest=passage_digest, workspace=workspace,
    )
    return content


def open_passage_with_address(
    reference: str, *, project_root: Path | str, include_history: bool = False, cached_title: str = "",
    passage_digest: str = "", workspace: str | Path | None = None,
) -> tuple[str, dict]:
    """Build the detail and its title from one verified, redacted source window."""

    workspace_filter = WorkspaceFilter(workspace) if workspace is not None else None
    unavailable = "Conversation export unavailable; search again"
    session, _, number = reference.partition("#")
    if not session or not number.isdigit():
        if workspace_filter is not None:
            raise ValueError("Expected SESSION#NUMBER")
        raise ValueError(f"Expected SESSION#NUMBER, got {reference!r}")
    position = int(number)
    root = Path(project_root)
    path = conversation_index_path(root)
    ledger = root / "data" / "index" / "session_ledger.json"
    generation = _ledger_identity(ledger) if workspace_filter is not None else None
    exports = None
    if workspace_filter is not None:
        exports = finalized_exports(root, only_session=session)
        if not exports or not workspace_filter.matches(session, exports[0][1]):
            raise ValueError(unavailable)
    removed = None if include_history else withdrawn_sources(HarnessPaths(project_root=root)).get(session)
    if removed and cached_title and removed.matches_text(cached_title):
        raise ValueError("The saved title includes withdrawn evidence. Search again for a current reference.")
    if exports is None:
        exports = finalized_exports(root, only_session=session)
    if not exports or not path.is_file():
        raise ValueError(unavailable)
    with contextlib.closing(_connect_read_only(path)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            if removed or passage_digest:
                raise ValueError("Conversation index changed; search again before opening this reference")
            # Old numeric links still open if the recorded contents match.
            source = db.execute(
                "SELECT role, request, body FROM passages WHERE session=? AND position=?", (session, position)
            ).fetchone()
        else:
            source = _indexed_source(db, session, position)
    if not source or (passage_digest and passage_digest != _passage_digest(source)):
        raise ValueError("The saved passage changed; search again")
    # The index may not have been refreshed after a deletion or edit. Read
    # neighbours from the current export, not from cached transcript copies.
    _, raw_path, display_date, stamp = exports[0]
    rows: list[tuple] = []
    if workspace_filter is None:
        passages = _source_passages(session, raw_path, display_date)
    else:
        header, talk = read_talk_with_header(raw_path, session=session, fallback_date=display_date, keep_repeats=True)
        if not workspace_filter.matches_header(session, header):
            raise ValueError(unavailable)
        passages = _talk_passages(session, header, talk)
    if removed:
        materialized = list(passages)
        hidden = removed.hidden_ids((mid, row.body) for row, mid, _ in materialized)
        passages = iter(materialized)
    nearby = deque(maxlen=NEIGHBOURS)
    for item in passages:
        if item[0].position == position:
            window = [*nearby, item, *islice(passages, NEIGHBOURS)]
            break
        nearby.append(item)
    else:
        raise ValueError(f"No passage {reference}; search again")
    for row, mid, rid in window:
        if row.position == position and (row.role, row.request, row.body, mid, rid)[:len(source)] != source:
            raise ValueError("The conversation source changed; search again")
        if removed:
            if mid in hidden:
                if row.position == position:
                    raise ValueError("This passage was corrected or withdrawn. Use --include-history for history.")
                continue
            request = "" if rid in hidden or _hidden(removed, rid, row.request) else row.request
            row = row._replace(request=request, title=session)
        rows.append((row.position, row.date, row.role, row.request, row.body, row.title, rid))
    match = next((row for row in rows if row[0] == position), None)
    if match is None:
        raise ValueError(f"No passage {reference}; search again")
    lines = [f"# {match[5]} ({session})"]
    if match[3]:
        lines.append(f"Request: {match[3]}")
    for number_found, date, role, request, body, _title, rid in rows:
        different = request != match[3] or (rid is not None and match[6] is not None and rid != match[6])
        label = " <- match" if number_found == position else " (other request)" if different else ""
        lines.append(f"\n[{date} {role}{label}]\n{body}")
    if workspace_filter is not None and (
        generation is None or export_stamp(raw_path) != stamp or _ledger_identity(ledger) != generation
    ):
        raise ValueError(unavailable)
    address = _passage_address(session, position, _mask(match[5]), passage_digest)
    if workspace_filter is not None:
        address["workspace_required"] = True
    return _mask("\n".join(lines)), address


def query_terms(query: str) -> list[str]:
    """Words of a question without question words; Korean nouns also without their particle."""

    target = target_query(query)
    terms = list(lettered_locations(target))
    for word in _WORD.findall(_SCRIPT_BOUNDARY.sub(" ", target).lower()):
        if word in _STOPWORDS:
            continue
        stem = _PARTICLE_ENDING.sub("", word)
        if (len(stem) > 1 or stem.isdigit()) and stem not in _STOPWORDS and stem not in terms:
            terms.append(stem)
    return terms


class _Passage(NamedTuple):
    session: str
    position: int
    title: str
    date: str
    role: str
    request: str
    body: str
    stamp: float | None
    sequence: int
    authored: float | None


def _hidden(removed: WithdrawnSession, message_id: int | None, text: str) -> bool:
    return removed.blocks(() if message_id is None else (message_id,), text)


def _candidates(db: sqlite3.Connection, terms: list[str], preference: int, intent: KnowledgeQuery | None,
                retired: dict[str, WithdrawnSession] | None, workspaces: dict[str, str],
                originals: dict[tuple[str, int], str], *, workspace_scoped: bool = False):
    """Filter before the shortlist fills, evaluating shared passages only once."""
    passages: dict[int, _Passage] = {}
    scores: dict[int, list[float]] = {}
    word = " OR ".join(f'"{term}"*' for term in terms)
    trigram = " OR ".join(f'"{term}"' for term in terms if len(term) >= 3)
    tie_order = "p.evidence_time DESC, p.sequence DESC, p.session" if preference >= 0 else "p.id"
    occurrence = "latest_id" if preference >= 0 else ""
    if intent and intent.scope.earliest:
        tie_order = "p.evidence_time IS NULL, p.evidence_time, p.sequence, p.session"
        occurrence = "earliest_id"
    # Keep scanning past rejected measurements without an unbounded table scan.
    scoped = intent and (intent.scope.requested or intent.scope.quantitative
                         or intent.scope.ordinals or intent.scope.floors or intent.scope.channels
                         or intent.asks_for_date or intent.asks_for_code)
    scan_limit = 4 * CANDIDATES if scoped or retired else CANDIDATES
    # Discard impossible units before the FTS shortlist is truncated. The
    # remaining rows must still pass the full subject/claim checks below.
    unit_bit = intent.scope.unit_bit if intent and not intent.supplemental_words else 0
    if unit_bit and not intent.scope.historical and len(intent.task.terms) >= 2:
        unit_bit |= STATUS_BIT
    predicate = "AND acs_workspace_session(p.session) " if workspace_scoped else ""
    if workspaces and intent and intent.inferred_workspace:
        # A basename can be shared by unrelated checkouts. Restrict both
        # lexical and fallback candidates *before* the bounded shortlist.
        db.create_function("acs_title_session", 1, workspaces.__contains__, deterministic=True)
        predicate += "AND acs_title_session(p.session) "
    if unit_bit:
        predicate += "AND (p.unit_mask & ?) "
    fields = ", p.message_id, p.request_id" if retired else ""
    hidden_by_session = {}
    scans = [("passage_words", word), ("passage_trigrams", trigram)]
    if workspaces:
        # Bounded fallback for translated replies with no literal overlap.
        # Apply exactly the same withdrawal, unit and focus checks as FTS.
        scans.append(("", "workspace"))
    passage_columns = (
        "p.session, p.position, p.title, p.date, p.role, p.request, p.body, p.evidence_time, p.sequence, p.authored"
    )
    columns_sql = f"doc.id, {passage_columns}, doc.position{fields}"
    # FTS stores one document per rendering. Join to its actual occurrence
    # before ranking so the selected source, timestamp and request ID agree.
    occurrence_id = f"coalesce(doc.{occurrence}, doc.id)" if occurrence else "doc.id"
    occurrence_join = f"JOIN passages p ON p.id = {occurrence_id}"
    for table, match in scans:
        if not match:
            continue
        if table:
            rows = db.execute(
                f"SELECT {columns_sql} FROM {table} JOIN passages doc ON doc.id = {table}.rowid {occurrence_join} "
                f"WHERE {table} MATCH ? {predicate}ORDER BY bm25({table}, 1.0, 0.5, 1.0), {tie_order} LIMIT ?",
                (match, unit_bit, scan_limit) if unit_bit else (match, scan_limit),
            )
        else:
            if sum(passages[i].session in workspaces for i in scores) >= CANDIDATES:
                break
            example_session = next(iter(workspaces))
            rows = db.execute(
                f"SELECT {columns_sql} FROM sessions s JOIN passages doc ON doc.session=s.session {occurrence_join} "
                "WHERE s.workspace_key=(SELECT workspace_key FROM sessions WHERE session=?) AND p.role='assistant' "
                "AND doc.rendering_position = doc.position "
                f"{predicate}ORDER BY {tie_order} LIMIT ?",
                (example_session, unit_bit, scan_limit) if unit_bit else (example_session, scan_limit),
            )
        accepted = 0
        for rank, (rowid, *columns) in enumerate(rows, start=1):
            if not table and rowid in passages:
                continue
            if rowid not in passages:
                row = _Passage(*columns[:10])
                if (workspaces and row.session not in workspaces and not (
                    intent.signals.subject.search(row.title) or intent.signals.subject.search(row.request)
                    or intent.signals.subject.search(row.body)
                )):
                    continue
                if retired and (removed := retired.get(row.session)):
                    # The rendered position is not a source ID. A single raw
                    # message can yield several chunks, all of which retire.
                    if row.session not in hidden_by_session:
                        hidden_by_session[row.session] = removed.hidden_ids(db.execute(
                            "SELECT message_id, body FROM passages WHERE session=? ORDER BY sequence", (row.session,),
                        ))
                    hidden = hidden_by_session[row.session]
                    mid, rid = columns[-2:]
                    if mid in hidden:
                        # A withdrawal can target one occurrence without
                        # withdrawing the same answer under another source ID.
                        alternatives = db.execute(
                            f"SELECT {passage_columns}, p.message_id, p.request_id FROM passages p "
                            f"WHERE p.session = ? AND p.rendering_position = ? ORDER BY {tie_order}",
                            (row.session, columns[10]),
                        )
                        alternative = next((values for values in alternatives if values[-2] not in hidden), None)
                        if alternative is not None:
                            row = _Passage(*alternative[:10])
                            mid, rid = alternative[-2:]
                    request = "" if rid in hidden or _hidden(removed, rid, row.request) else row.request
                    body = "" if mid in hidden else row.body
                    row = row._replace(body=body, request=request, title=row.session)
                    if row.session not in workspaces and not any(term in f"{body} {request}".lower() for term in terms):
                        row = row._replace(body="")
                if intent and row.body:
                    body = intent.focus(row.body, title=row.title, request=row.request, topic=row.title,
                                        workspace=workspaces.get(row.session, ""))
                    if body != row.body:
                        # Keep the adjacent correction for comparing revisions
                        # only. Never put excluded clauses in the preview.
                        if body and preference >= 0:
                            originals[row.session, row.position] = row.body
                        row = row._replace(body=body)
                passages[rowid] = row
            if not passages[rowid].body:
                continue
            scores.setdefault(rowid, []).append(1.0 / (RRF_K + (rank if table else CANDIDATES // 3)))
            accepted += 1
            if accepted >= CANDIDATES:
                break
    for key, votes in scores.items():
        yield passages[key], votes


def _ranked_rows(
    db: sqlite3.Connection, terms: list[str], preference: int, intent: KnowledgeQuery | None = None,
    *, include_history: bool = False, per_session: int = MAX_PER_SESSION,
    retired: dict[str, WithdrawnSession] | None = None,
    workspaces: dict[str, str] | None = None,
    groups: RevisionGroups | None = None,
    workspace_scoped: bool = False,
) -> list[tuple]:
    """Fuse word and substring rankings, then break close relevance with recency."""
    scope = intent.scope if intent else None
    ranked: list[tuple[float, _Passage]] = []
    title_only = set()
    supported = set()
    subject = intent.signals.subject if intent else None
    workspaces = workspaces or {}
    named_sessions = set(workspaces)
    preceding = {}
    originals: dict[tuple[str, int], str] = {}
    candidates = _candidates(db, terms, preference, intent, retired, workspaces, originals,
                             workspace_scoped=workspace_scoped)
    if workspaces:
        anchor = set(query_terms(next(iter(workspaces.values()))))
        terms = [term for term in terms if term not in anchor] or terms
    for row, votes in candidates:
        body, around = row.body.lower(), f"{row.title} {row.request}".lower()
        anchor = subject and (subject.search(body) or subject.search(around))
        anchored = bool(anchor)
        if workspaces and row.session not in workspaces and not anchored:
            continue
        if anchored:
            named_sessions.add(row.session)
            if row.role == "assistant":
                preceding[row.session, row.sequence + 2] = anchor.group()
        # Both indexes can vote for the very same word. Count agreement
        # strongly only when it spans the query, not for a single long
        # inflection among many two-character words. A lone vote stays whole.
        found, overlap = 0.0, 0
        in_body = []
        for term in terms:
            if term in body:
                in_body.append(term)
                found += 1
            elif term in around:
                found += 0.5
            else:
                continue
            overlap += len(term) >= 3
        score = max(votes)
        if len(votes) > 1:
            score += min(votes) * (overlap / len(terms)) ** 2
        indirect = intent.indirect_support(row.body, row.request) if intent and row.role == "assistant" else 0
        needs_support = (intent and intent.detailed_question and not indirect
                         and not intent.task.supports_topic(body, row.request))
        # Query words cannot span a statement separator. With fewer than
        # two body matches, splitting cannot change the strongest count.
        local = len(in_body)
        if local >= 2 or needs_support:
            clauses = _STATEMENT.split(body)
            if local >= 2 and len(clauses) > 1:
                local = max(sum(term in part for term in in_body) for part in clauses)
            # Task terms omit evaluative words (e.g. "result"). Keep an
            # answer when one statement still covers two query words and
            # one of them identifies the task. Titles cannot supply either.
            if needs_support and (row.role != "assistant" or not any(intent.supported_statement(p) for p in clauses)):
                continue
        # A long answer can repeat the topic in several unrelated sections.
        # Keep question context useful when the answer contains only a value.
        if local:
            found = 0.25 * found + 0.75 * local
        corroboration = intent.signals.corroboration(row.body, row.request) if intent and row.role == "assistant" else 0
        if row.session in workspaces:
            if not found and not corroboration:
                continue
            anchored = True
            # The direct word and substring votes often repeat a project
            # title. Rank this subset by supporting evidence in the reply.
            score = 1 / RRF_K + (score - 1 / RRF_K) * 0.25
        request = row.request.lower() if not local else ""
        if local or (anchored and corroboration) or (request and any(term in request for term in terms)):
            supported.add(row.session)
        else:
            title_only.add((row.session, row.position))
        if scope and scope.count_match(body):
            found += 2
        if intent and row.role == "assistant":
            found += corroboration + intent.signals.answer_weight(intent.answer_clause(row.body))
            # A literal identifier in the answer is more specific than an
            # incidental occurrence of words such as "file" or "release".
            if intent.identifiers:
                found += 2 * len(intent.identifiers.intersection(re.findall(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", body)))
            if not subject and not intent.cue:
                found += intent.task.support(row.body, row.request)
                found += indirect
            elif subject and intent.task.explains_incident(row.body):
                found += 2
            if preference >= 0 and intent.signals.revision(row.body):
                found += 2
        if row.role == "user":  # a repeated question is worth less than its answer
            score *= 0.7
        ranked.append((score * (0.5 + found / len(terms)), row))
    if subject and not named_sessions:
        return []
    if named_sessions:
        ranked = [(score, row) for score, row in ranked if row.session in named_sessions]
    if intent and not include_history:
        observations = [
            Observation(i, row.body, row.request, row.authored, row.session,
                        " ".join((row.title, workspaces.get(row.session, ""), preceding.get((row.session, row.sequence), ""))),
                        answer=row.role == "assistant", order=row.sequence + 1,
                        original=originals.get((row.session, row.position), ""))
            for i, (_, row) in enumerate(ranked)
        ]
        # Target selection may contain none of the setting query's words.
        # Only consult an intact preceding pair, never a retired transcript.
        targets: dict[str, dict[int, str]] = {}
        for item in observations:
            if item.order < 4 or not (item.assigned or item.rejected_setting) or (retired and item.source in retired):
                continue
            if item.source not in targets:
                targets[item.source] = {
                    sequence: target for sequence, request, reply in db.execute(
                        "SELECT sequence, request, body FROM passages WHERE session=? AND role='assistant' "
                        "AND length(body)<=160 AND length(request)<=160", (item.source,),
                    ) if (target := selected_target(request, reply))
                }
            if target := targets[item.source].get(item.order - 3):
                observations[item.index] = replace(item, setting_target=target)
        excluded = intent.superseded(observations, groups)
        ranked = [item for i, item in enumerate(ranked) if i not in excluded]
    if title_only:
        # An inherited session title must not fill a second slot with an
        # unrelated request when the same conversation has direct evidence.
        ranked = [(score, row) for score, row in ranked
                  if row.session not in supported or (row.session, row.position) not in title_only]
    earliest = bool(scope and scope.earliest)
    if preference >= 0 or earliest:
        # Unknown times get no boost. Transcript order resolves equal times,
        # as can happen for several excerpts or legacy timestamps.
        chronology = sorted({(row.stamp, row.sequence) for _, row in ranked if row.stamp is not None}, reverse=earliest)
        strength = _RECENCY_BOOST[1 if earliest else preference] / max(1, len(chronology) - 1)
        bonus = {key: rank * strength for rank, key in enumerate(chronology)}
        ranked = [(score * (1 + bonus.get((row.stamp, row.sequence), 0)), row) for score, row in ranked]
    ranked.sort(key=lambda item: (-item[0], item[1].session, item[1].sequence))
    if (scope and scope.single_question and not scope.comparing and not intent.supplemental_words
            and preference >= 0 and len(terms) >= 4):
        ranked = list(_distinct_requests(ranked, per_session))
    return [(round(score, 6), *row[:-3]) for score, row in ranked]


def _distinct_requests(ranked: list[tuple[float, _Passage]], per_session: int) -> Iterator[tuple[float, _Passage]]:
    """Prefer a second relevant answer over a second chunk of a long answer.

    The first result never moves. When no comparable answer exists, allow
    both passages through so a long explanation is still discoverable.
    """
    best: dict[str, float] = {}
    requests: dict[str, set[str]] = {}
    candidates = []
    for score, row in ranked:
        if score < 0.8 * best.setdefault(row.session, score):
            continue
        if row.request and row.role == "assistant":
            requests.setdefault(row.session, set()).add(row.request)
        candidates.append((score, row))
    seen = set()
    for score, row in candidates:
        if row.request and len(requests.get(row.session, ())) >= per_session:
            key = (row.session, row.request)
            if key in seen:
                continue
            seen.add(key)
        yield score, row


def _passage_address(session: str, position: int, title: str, passage_digest: str) -> dict:
    return {
        "source_type": "conversation",
        "source_path": f"conversations.sqlite:{session}:{position}",
        "reference": f"{session}#{position}",
        "passage_digest": passage_digest,
        "title": title,
        "provenance": [f"conversation:{session}#passage={position}"],
    }


def _hit(
    score: float, session: str, position: int, title: str, date: str, role: str, body: str, terms: list[str],
    *, preferred: str = "", passage_digest: str = "",
) -> RetrievalHit:
    payload = _passage_address(session, position, title, passage_digest)
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type="conversation",
        source_path=str(payload["source_path"]),
        title=title,
        snippet=f"[{date} {role}] {_mask(best_snippet(body, terms, preferred=preferred))}",
        score=score,
        provenance=payload["provenance"],
    )


def best_snippet(text: str, terms: list[str], *, width: int = 500, preferred: str = "") -> str:
    """Show the matching rule or quantity in context before maximizing word overlap."""

    compact = " ".join(text.split())
    if len(compact) <= width:
        return compact
    lower = compact.lower()
    focus = " ".join(preferred.split())[:width].lower()
    amounts = {term for term in terms if term.isdigit() and len(term) > 1}
    values = [m.span() for m in re.finditer(r"\d+", lower) if m.group() in amounts] if amounts else []
    starts = [*range(0, len(compact) - width, 50), len(compact) - width]

    def score(start: int):
        window = lower[start:start + width]
        return (bool(focus and focus in window), sum(start <= a and b <= start + width for a, b in values),
                sum(term in window for term in terms), -start)

    best = max(starts, key=score)
    if not any(term in lower for term in terms):
        return make_snippet(text, terms)
    return f"{'...' if best else ''}{compact[best : best + width]}{'...' if best + width < len(compact) else ''}"


def _source_passages(
    session: str, raw_path: Path, display_date: str,
) -> Iterator[tuple[_Passage, int | None, int | None]]:
    header, talk = read_talk_with_header(raw_path, session=session, fallback_date=display_date, keep_repeats=True)
    yield from _talk_passages(session, header, talk)


def _talk_passages(
    session: str, header: dict, talk: list[Message],
) -> Iterator[tuple[_Passage, int | None, int | None]]:
    title = " ".join(str(header.get("title") or "").split())[:120] or session
    # The preceding clock is a ranking hint only. A missing message time
    # cannot prove that this claim supersedes one in a different transcript.
    last_time = evidence_time(header.get("started_at")) or evidence_time(header.get("ended_at"))
    request = ""
    request_id = None
    legacy_position = sequence = 0
    seen = set()
    for message in talk:
        timestamp = message.timestamp
        clock = evidence_time(timestamp)
        last_time = clock or last_time
        date = message.date
        if clock is not None and str(timestamp).replace(".", "", 1).isdigit():
            date = datetime.fromtimestamp(clock, timezone.utc).date().isoformat()
        if message.role == "user":
            request = " ".join(message.text.split())[:REQUEST_CHARS]
            request_id = message.message_id
        key = message.rendering
        repeated = key in seen
        seen.add(key)
        role = "commentary" if message.commentary else message.role
        for body in split_passages(message):
            position = _REPEATED_POSITION + sequence if repeated else legacy_position
            row = _Passage(session, position, title, date, role, request, body, last_time, sequence, clock)
            yield row, message.message_id, request_id
            sequence += 1
            if not repeated:
                legacy_position += 1


def _update_session(
    db: sqlite3.Connection, session: str, raw_path: Path, display_date: str, stamp: str,
    classify: Callable[[str], int], *, existing: bool,
) -> int:
    try:
        source = read_artifact_text(raw_path)
    except (*ARCHIVE_READ_ERRORS, ValueError):
        source = ""
    digest = hashlib.sha256(source.encode("utf-8")).digest()
    if existing:
        previous = db.execute("SELECT source_digest FROM sessions WHERE session=?", (session,)).fetchone()
        if previous == (digest,):
            # Compression, restoration or a timestamp change alone leaves
            # the uncompressed source intact. Keep all original row IDs.
            db.execute("UPDATE sessions SET stamp=? WHERE session=?", (stamp, session))
            return 0
        _delete_session(db, session)
    header, talk = parse_talk(source, session=session, fallback_date=display_date, keep_repeats=True)
    documents: dict[tuple[str, str, str], _Passage] = {}
    occurrences: dict[int, tuple[_Passage, _Passage]] = {}

    def source_rows():
        for row, mid, rid in _talk_passages(session, header, talk):
            first = documents.setdefault((row.role, row.request, row.body), row)
            if row is not first:
                earliest, latest = occurrences.get(first.position, (first, first))
                earliest = min(earliest, row, key=lambda p: (p.stamp is None, p.stamp or 0, p.sequence))
                latest = max(latest, row, key=lambda p: (p.stamp is not None, p.stamp or 0, p.sequence))
                occurrences[first.position] = (earliest, latest)
            yield (*row, 0 if row.role == "commentary" else classify(row.body), mid, rid, first.position)

    db.executemany(
        "INSERT INTO passages(session, position, title, date, role, request, body, evidence_time, sequence, authored, "
        "unit_mask, message_id, request_id, rendering_position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        source_rows(),
    )
    db.executemany(
        "UPDATE passages AS doc SET "
        "earliest_id = (SELECT p.id FROM passages p WHERE p.session = doc.session AND p.position = ?), "
        "latest_id = (SELECT p.id FROM passages p WHERE p.session = doc.session AND p.position = ?) "
        "WHERE session = ? AND position = ?",
        ((first.position, last.position, session, position) for position, (first, last) in occurrences.items()),
    )
    missing = header.get("id") == session and header.get("cwd") in (None, "")
    db.execute("INSERT INTO sessions(session, stamp, workspace_key, missing_cwd, source_digest) VALUES (?, ?, ?, ?, ?)",
               (session, stamp, workspace_key(header.get("cwd")), int(missing), digest))
    return 1


def _index_passages(db: sqlite3.Connection, session: str | None = None) -> None:
    """Index one copy of each final rendering. Keep every occurrence for opening."""
    documents = (
        "SELECT id, title, request, body FROM passages "
        "WHERE role != 'commentary' AND rendering_position = position"
    )
    if session is not None:
        documents += " AND session = ?"
    for table in ("passage_words", "passage_trigrams"):
        db.execute(
            f"INSERT INTO {table}(rowid, title, request, body) {documents} ORDER BY id",
            () if session is None else (session,),
        )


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
        db.execute("CREATE TABLE sessions (session TEXT PRIMARY KEY, stamp TEXT NOT NULL, "
                   "workspace_key TEXT NOT NULL, missing_cwd INTEGER NOT NULL, source_digest BLOB NOT NULL)")
        db.execute("CREATE INDEX session_workspace ON sessions(workspace_key)")
        db.execute(
            "CREATE TABLE passages (id INTEGER PRIMARY KEY, session TEXT NOT NULL, position INTEGER NOT NULL, "
            "title TEXT NOT NULL, date TEXT NOT NULL, role TEXT NOT NULL, request TEXT NOT NULL, "
            "body TEXT NOT NULL, evidence_time REAL, sequence INTEGER NOT NULL, authored REAL, unit_mask INTEGER NOT NULL, "
            "message_id INTEGER, request_id INTEGER, rendering_position INTEGER NOT NULL, "
            "earliest_id INTEGER, latest_id INTEGER)"
        )
        db.execute("CREATE INDEX passage_position ON passages(session, position)")
        db.execute("CREATE INDEX passage_rendering ON passages(session, rendering_position)")
        for table, tokenizer in (("passage_words", "unicode61"), ("passage_trigrams", "trigram")):
            db.execute(f"CREATE VIRTUAL TABLE {table} USING fts5(title, request, body, tokenize='{tokenizer}')")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return _known_sessions(db)


def _mask(text: str) -> str:
    return sanitize_llm_text(text, safety=_SAFETY)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_LOCK_TIMEOUT_SECONDS)
