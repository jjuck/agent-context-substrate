"""Build a retrieval eval set from real, consecutive sessions in the same workspace.

The question ACS should answer at the start of a session is "what did I already
do here?". For each pair of sessions A then B that ran in the same folder, B's
first request is the query and A is the expected answer: any hit that comes from
A (its packet, atoms, recovery brief) counts. Hits from sessions that started at
or after B are ignored when scoring, since they did not exist when B began.

Session ids, working folders and start times come from the finalize ledger and the
head of each raw export; only the later session of each pair is parsed in full.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
import json
import re

from .artifact_archive import ARCHIVE_READ_ERRORS, artifact_exists, open_artifact, read_artifact_text
from .session_start import _normalized_parts, read_session_cwd


_SESSION_ID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\d{8}_\d{6}_[0-9a-f]{6,}",
    re.IGNORECASE,
)
_HEAD_BYTES = 64 * 1024
_INJECTED_PREFIXES = (
    "<",
    "# agents.md",
    "caveat:",
    "use this agent context substrate",
    "read the agent context substrate",
    # Claude Code's context-compaction continuation, not something the person typed.
    "this session is being continued from a previous conversation",
)
MIN_QUERY_CHARS = 12
MIN_USER_TURNS = 2
MAX_QUERY_CHARS = 300


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    workspace: tuple[str, ...]
    started_at: datetime
    ended_at: datetime
    raw_export_path: Path
    source: str


def session_ids_in(values: Iterable[str]) -> set[str]:
    found: set[str] = set()
    for value in values:
        found.update(match.lower() for match in _SESSION_ID_PATTERN.findall(str(value)))
    return found


def load_session_infos(project_root: Path | str) -> list[SessionInfo]:
    ledger_path = Path(project_root) / "data" / "index" / "session_ledger.json"
    try:
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    records = ledger.get("session_finalize") if isinstance(ledger, dict) else None
    infos: list[SessionInfo] = []
    for record in (records or {}).values():
        if not isinstance(record, dict) or record.get("status") != "completed":
            continue
        artifacts = record.get("artifact_paths") or {}
        raw_path = Path(str(artifacts.get("raw_export_path") or ""))
        packet_path = Path(str(artifacts.get("packet_json_path") or ""))
        if not artifact_exists(raw_path) or not packet_path.is_file():
            continue
        header = _read_session_header(raw_path)
        cwd = read_session_cwd(raw_path)
        started = _parse_time(header.get("started_at"))
        ended = _parse_time(header.get("ended_at")) or _parse_time(record.get("updated_at"))
        workspace = _normalized_parts(cwd) if cwd else ()
        if not workspace or started is None or ended is None:
            continue
        infos.append(
            SessionInfo(
                session_id=str(record.get("session_id") or ""),
                workspace=workspace,
                started_at=started,
                ended_at=ended,
                raw_export_path=raw_path,
                source=str(header.get("source") or ""),
            )
        )
    return infos


def session_start_times(project_root: Path | str) -> dict[str, datetime]:
    return {info.session_id.lower(): info.started_at for info in load_session_infos(project_root)}


def build_session_pair_queries(
    project_root: Path | str,
    *,
    max_pairs: int = 60,
    max_gap_days: float = 14.0,
) -> list[dict[str, Any]]:
    """Eval queries (newest pairs first) in the eval-retrieval queries.jsonl format."""

    by_workspace: dict[tuple[str, ...], list[SessionInfo]] = {}
    for info in load_session_infos(project_root):
        by_workspace.setdefault(info.workspace, []).append(info)
    pairs: list[tuple[SessionInfo, SessionInfo]] = []
    for sessions in by_workspace.values():
        sessions.sort(key=lambda info: info.started_at)
        for earlier, later in zip(sessions, sessions[1:]):
            if earlier.ended_at > later.ended_at:
                continue  # the earlier session kept going past the later one: not a hand-over
            if later.started_at - earlier.ended_at > timedelta(days=max_gap_days):
                continue
            pairs.append((earlier, later))
    pairs.sort(key=lambda pair: pair[1].started_at, reverse=True)
    queries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for earlier, later in pairs:
        requests = authored_user_messages(later.raw_export_path)
        # One-shot runs (codex exec smoke tests, subagent tasks) are scripted, not a person
        # picking up earlier work: keep sessions with a back-and-forth.
        if len(requests) < MIN_USER_TURNS:
            continue
        query = requests[0][:MAX_QUERY_CHARS]
        key = query.casefold()
        if key in seen:
            continue
        # A forked session starts with its parent's history, so its first request is the
        # parent's own text: that pair would measure copying, not recall.
        if first_user_request(earlier.raw_export_path).casefold() == key:
            continue
        seen.add(key)
        queries.append(
            {
                "id": f"pair-{later.session_id}",
                "category": f"next_session_{later.source or 'unknown'}".replace("-", "_"),
                "query": query,
                "expected_sessions": [earlier.session_id],
                "before": later.started_at.isoformat(),
            }
        )
        if len(queries) >= max_pairs:
            break
    return queries


def first_user_request(raw_export_path: Path) -> str:
    """The first user message that the person typed (not injected instructions or context)."""

    requests = authored_user_messages(raw_export_path)
    return requests[0][:MAX_QUERY_CHARS] if requests else ""


def authored_user_messages(raw_export_path: Path) -> list[str]:
    try:
        payload = json.loads(read_artifact_text(raw_export_path))
    except (*ARCHIVE_READ_ERRORS, ValueError):
        return []
    messages = payload.get("messages") if isinstance(payload, dict) else None
    authored: list[str] = []
    for message in messages or []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = " ".join(str(message.get("content") or "").split())
        if len(text) < MIN_QUERY_CHARS or text.casefold().startswith(_INJECTED_PREFIXES):
            continue
        if text in authored:
            continue  # Codex records each prompt twice (response item and user_message event)
        authored.append(text)
    return authored


def _read_session_header(raw_path: Path) -> dict[str, str]:
    try:
        with open_artifact(raw_path) as handle:
            head = handle.read(_HEAD_BYTES).decode("utf-8", errors="ignore")
    except ARCHIVE_READ_ERRORS:
        return {}
    header: dict[str, str] = {}
    for key in ("started_at", "ended_at", "source"):
        match = re.search(rf'"{key}"\s*:\s*("(?:[^"\\]|\\.)*")', head)
        if match:
            try:
                header[key] = str(json.loads(match.group(1)))
            except ValueError:
                continue
    return header


def _parse_time(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
        try:
            return datetime.fromtimestamp(float(text), tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
