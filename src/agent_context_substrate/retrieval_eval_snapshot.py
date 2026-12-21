"""Immutable, fail-closed evaluation snapshots, filtered before derived indexes exist.

snapshot.json maps corpus-relative paths to availability times. JSONL rows may
instead carry available_at (or conservative creation/update times). Undated
material is excluded at a cutoff; wiki pages require explicit manifest dates.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from .retrieval_eval_pairs import session_ids_in
from .retrieval_types import RetrievalHit


def parse_time(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
        return datetime.fromtimestamp(float(text), tz=timezone.utc)
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _source_time(value: Any) -> datetime | None:
    try:
        return parse_time(value)
    except (ValueError, TypeError, OverflowError, OSError):
        # Invalid metadata is not permission to infer an earlier availability.
        return datetime.max.replace(tzinfo=timezone.utc)


def availability(row: dict[str, Any]) -> datetime | None:
    # An updated aggregate is unavailable until its last modification, even when
    # it cites old sessions. Never infer historical availability from file mtime.
    times = [
        _source_time(row.get(key))
        for key in (
            "available_at",
            "updated_at",
            "created_at",
            "generated_at",
            "first_seen",
            "last_seen",
            "ended_at",
            "event_time",
            "ingested_at",
            "reviewed_at",
        )
        if row.get(key) is not None and row.get(key) != ""
    ]
    for key in ("session", "metadata"):
        if isinstance(row.get(key), dict):
            times.append(availability(row[key]))
    return max((value for value in times if value is not None), default=None)


def _source_files(root: Path, name: str):
    def plain(path: Path) -> bool:
        try:
            stat = path.lstat()
            return not path.is_symlink() and not (getattr(stat, "st_file_attributes", 0) & 0x400)
        except OSError:
            return False

    if not plain(root) or (name == "project" and not plain(root / "data")):
        return
    roots = [root / "data" / "atoms", root / "data" / "exports"] if name == "project" else [root]
    excluded = {"raw", "archive", "archives", "topic_map", "topic_maps", "__pycache__"}
    for start in roots:
        if not plain(start):
            continue
        for directory, dirs, files in os.walk(start, followlinks=False):
            parent = Path(directory)
            dirs[:] = sorted(item for item in dirs if item not in excluded and plain(parent / item))
            for filename in sorted(files):
                path = parent / filename
                if plain(path):
                    yield path


def stage_snapshot(
    project: Path,
    wiki: Path,
    destination: Path,
    *,
    cutoff: str | None,
    manifest: dict[str, Any] | None = None,
    session_ends: dict[str, datetime] | None = None,
) -> tuple[Path, Path, dict[str, Any]]:
    before = parse_time(cutoff)
    manifest = manifest or {}
    session_ends = session_ends or {}

    def known_time(row, path):
        own = availability(row)
        # Session end is a conservative availability bound for legacy artifacts.
        candidates = session_ids_in([str(path), json.dumps(row)])
        times = [session_ends[sid] for sid in candidates if sid in session_ends]
        values = [value for value in [own, *times] if value is not None]
        return max(values, default=None)

    entries: list[dict[str, Any]] = []
    excluded = 0
    for name, root in (("project", project), ("wiki", wiki)):
        target_root = destination / name
        target_root.mkdir(parents=True, exist_ok=True)
        for path in _source_files(root, name):
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(root)
            if name == "wiki" and path.suffix != ".md":
                continue
            # Never reuse derived indexes, graphs, archives or machine-local state.
            if name == "project" and (
                relative.parts[:2] not in (("data", "atoms"), ("data", "exports"))
                or any(part in {"topic_maps", "topic_map", "archives", "archive", "raw"} for part in relative.parts)
                or path.suffix not in {".json", ".jsonl", ".md"}
            ):
                continue
            key = f"{name}/{relative.as_posix()}"
            declared = manifest.get("files", {}).get(key)
            declared_time = _source_time(declared.get("available_at") if isinstance(declared, dict) else declared)
            data = path.read_bytes()
            if before is not None:
                if declared_time is not None and declared_time >= before:
                    excluded += 1
                    continue
                if path.suffix == ".jsonl":
                    kept = []
                    for line in data.decode("utf-8").splitlines():
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        known = [value for value in (known_time(row, path), declared_time) if value is not None]
                        when = max(known, default=None)
                        if when is not None and when < before:
                            kept.append(json.dumps(row, ensure_ascii=False, sort_keys=True))
                        else:
                            excluded += 1
                    data = ("\n".join(kept) + "\n").encode("utf-8")
                else:
                    row = json.loads(data) if path.suffix == ".json" else {}
                    known = [
                        value
                        for value in (known_time(row, path) if isinstance(row, dict) else None, declared_time)
                        if value is not None
                    ]
                    when = max(known, default=None)
                    if when is None or when >= before:
                        excluded += 1
                        continue
            target = target_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            entries.append(
                {"path_sha256": hashlib.sha256(key.encode()).hexdigest(), "sha256": hashlib.sha256(data).hexdigest()}
            )
    digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
    return (
        destination / "project",
        destination / "wiki",
        {
            "sha256": digest,
            "cutoff_exclusive": cutoff,
            "files": entries,
            "excluded": excluded,
            "unknown_time_policy": "exclude" if before else "legacy_unbounded",
        },
    )


def recent_session_hits(
    project: Path, *, count: int, limit: int, context_chars: int, session_ends: dict[str, datetime] | None = None
) -> list[RetrievalHit]:
    """Query-independent baseline: newest N dated sessions, bounded context.

    A rank is one session's supplied context; only references actually supplied
    within the character budget count as evidence. Wiki material is not supplied.
    """
    session_ends = session_ends or {}
    sessions: dict[str, dict[str, Any]] = {}
    for path in sorted((project / "data").rglob("*")):
        if not path.is_file() or path.suffix not in {".json", ".jsonl"}:
            continue
        if path.suffix == ".jsonl":
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        else:
            rows = [json.loads(path.read_text(encoding="utf-8"))]
        for row in rows:
            if not isinstance(row, dict):
                continue
            session = row.get("session")
            sid = str(row.get("session_id") or (session.get("id") if isinstance(session, dict) else "") or "")
            if not sid:
                candidates = session_ids_in([json.dumps(row)])
                sid = next(iter(candidates)) if len(candidates) == 1 else ""
            known = [value for value in (availability(row), session_ends.get(sid.lower())) if value is not None]
            when = max(known, default=None)
            if not sid or when is None:
                continue
            entry = sessions.setdefault(sid, {"when": when, "rows": []})
            entry["when"] = max(entry["when"], when)
            entry["rows"].append((row, path.stem.rstrip("s")))
    hits = []
    remaining = context_chars
    for sid, entry in sorted(sessions.items(), key=lambda item: (item[1]["when"], item[0]), reverse=True)[:count]:
        refs = set()
        supplied = []
        for row, kind in entry["rows"]:
            text = json.dumps(row, ensure_ascii=False, sort_keys=True)
            if len(text) > remaining:
                continue
            remaining -= len(text)
            supplied.append(text)
            refs.update(str(ref) for ref in row.get("source_refs", []))
            refs.update(f"session:{session}" for session in session_ids_in([sid]))
            if row.get("atom_id"):
                refs.add(f"{kind}:{row['atom_id']}")
        if supplied:
            hits.append(
                RetrievalHit(
                    hit_id=f"recent:{sid}",
                    source_type="recent_session",
                    source_path="",
                    title=sid,
                    snippet="\n".join(supplied),
                    score=1.0,
                    provenance=sorted(refs),
                )
            )
    return hits[:limit]
