"""Best-effort lookup of message roles for atom provenance (user / tool / assistant)."""

from __future__ import annotations

from pathlib import Path
import json
import sqlite3

from .artifact_archive import ARCHIVE_READ_ERRORS, artifact_exists, read_artifact_text
from .atoms import source_kind_for
from .models import MicroSummaryV2
from .paths import HarnessPaths

# Adapters that export their session bundles as JSON under data/exports/raw/<dir>/<session_id>.json.
_RAW_BUNDLE_DIRS = {"codex": "codex", "claude-code": "claude"}


def load_message_roles(*, paths: HarnessPaths, micro_summaries: list[MicroSummaryV2]) -> dict[str, dict[int, str]]:
    """Map session_id -> {message_id: role}. Missing sources yield no entry (source_kind stays unknown)."""

    roles: dict[str, dict[int, str]] = {}
    for micro in micro_summaries:
        if micro.session_id in roles:
            continue
        source = micro.provenance.source if micro.provenance else ""
        raw_dir = _RAW_BUNDLE_DIRS.get(source)
        if raw_dir is not None:
            found = _roles_from_raw_bundle(paths.project_root / "data" / "exports" / "raw" / raw_dir, micro.session_id)
        else:
            found = _roles_from_state_db(paths.state_db_path, micro.session_id)
        if found:
            roles[micro.session_id] = found
    return roles


def _roles_from_raw_bundle(directory: Path, session_id: str) -> dict[int, str]:
    path = directory / f"{session_id}.json"
    # Session ids come from our own summaries, but never follow one outside the export dir.
    if path.resolve(strict=False).parent != directory.resolve(strict=False) or not artifact_exists(path):
        return {}
    try:
        payload = json.loads(read_artifact_text(path))
    except (*ARCHIVE_READ_ERRORS, json.JSONDecodeError):
        return {}
    messages = payload.get("messages") if isinstance(payload, dict) else None
    roles: dict[int, str] = {}
    for message in messages if isinstance(messages, list) else []:
        if isinstance(message, dict) and isinstance(message.get("id"), int):
            roles[message["id"]] = str(message.get("role") or "")
    return roles


def _roles_from_state_db(db_path: Path, session_id: str) -> dict[int, str]:
    if not db_path.is_file():
        return {}
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            rows = connection.execute("SELECT id, role FROM messages WHERE session_id = ?", (session_id,)).fetchall()
    except sqlite3.Error:
        return {}
    return {int(row[0]): str(row[1] or "") for row in rows}


# Evidence ref prefix -> where that adapter's message roles live.
_REF_PREFIX_SOURCES = {"codex-thread": "codex", "claude-session": "claude-code", "hermes-session": ""}


def source_kind_for_refs(*, paths: HarnessPaths, refs: list[str]) -> str:
    """Strongest role behind raw evidence refs like ``codex-thread:<id>#messages=1,2``."""

    best = "unknown"
    rank = {"user": 0, "tool": 1, "assistant": 2, "unknown": 3}
    for ref in refs:
        prefix, _, rest = ref.partition(":")
        if prefix not in _REF_PREFIX_SOURCES or "#messages=" not in rest:
            continue
        session_id, _, ids_text = rest.partition("#messages=")
        try:
            message_ids = [int(value) for value in ids_text.split(",") if value.strip()]
        except ValueError:
            continue
        source = _REF_PREFIX_SOURCES[prefix]
        raw_dir = _RAW_BUNDLE_DIRS.get(source)
        if raw_dir is not None:
            roles = _roles_from_raw_bundle(paths.project_root / "data" / "exports" / "raw" / raw_dir, session_id)
        else:
            roles = _roles_from_state_db(paths.state_db_path, session_id)
        kind = source_kind_for(message_ids, roles)
        if rank[kind] < rank[best]:
            best = kind
    return best
