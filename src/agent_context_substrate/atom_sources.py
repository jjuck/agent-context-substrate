"""Best-effort lookup of message roles for atom provenance (user / tool / assistant)."""

from __future__ import annotations

from pathlib import Path
import json
import sqlite3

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
    if path.resolve(strict=False).parent != directory.resolve(strict=False) or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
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
