"""Atoms as a knowledge-mode retrieval source (issue #11, B1).

Atoms with the same ``content_key`` (the same normalized statement extracted from
several sessions) collapse into one hit whose provenance lists every atom id and every
source ref, so the caller sees one answer with all of its evidence instead of N copies.
Lifecycle filtering (superseded/retracted/tombstoned) happens in ``search_knowledge``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from hashlib import sha256
from pathlib import Path
from typing import Any
import json

from .atoms import atom_content_key
from .retrieval_ids import decode_hit_id
from .retrieval_ids import encode_hit_id
from .retrieval_scoring import make_snippet, score_text
from .retrieval_sources import json_search_text
from .retrieval_types import RetrievalHit
from .safe_paths import is_safe_project_artifact_path

# (file, kind, text field) for every atom type that carries a searchable statement.
ATOM_SOURCES = (
    ("claims.jsonl", "claim", "text"),
    ("decisions.jsonl", "decision", "text"),
    ("concepts.jsonl", "concept", "name"),
    ("entities.jsonl", "entity", "name"),
    ("questions.jsonl", "question", "text"),
)
ATOM_SOURCE_PATHS = {kind: f"data/atoms/{filename}" for filename, kind, _ in ATOM_SOURCES}
_ATOM_TEXT_FIELDS = {kind: text_field for _, kind, text_field in ATOM_SOURCES}
EVIDENCE_PREVIEW = 3


@dataclass
class _AtomGroup:
    kind: str
    content_key: str
    text: str
    searchable: str
    atom_ids: list[str] = field(default_factory=list)
    source_refs: list[str] = field(default_factory=list)
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)

    @cached_property
    def atom_digests(self) -> dict[str, str]:
        # A group lives for one search or index build. Fingerprint only emitted
        # documents, once, even when several FTS rankings verify the same group.
        return {atom_id: _atom_digest(row) for atom_id, row in self.rows.items()}


def search_atoms(
    terms: list[str], project_root: Path, *, groups: dict[tuple[str, str], _AtomGroup] | None = None,
) -> list[RetrievalHit]:
    hits: list[RetrievalHit] = []
    for group in (load_atom_groups(project_root) if groups is None else groups).values():
        score = score_text(group.searchable, terms)
        if score <= 0:
            continue
        hits.append(_group_hit(group, terms=terms, score=score))
    return hits


def read_atom_sources(project_root: Path) -> dict[str, list[dict] | None]:
    return {kind: load_atom_rows(project_root, kind) for kind in ATOM_SOURCE_PATHS}


def load_atom_groups(
    project_root: Path, *, sources: dict[str, list[dict] | None] | None = None,
) -> dict[tuple[str, str], _AtomGroup]:
    groups: dict[tuple[str, str], _AtomGroup] = {}
    if sources is None:
        sources = read_atom_sources(project_root)
    for kind in ATOM_SOURCE_PATHS:
        for row in sources.get(kind) or ():
            atom_id = str(row.get("atom_id") or "")
            content_key = verified_atom_key(kind, row)
            if not atom_id or not content_key:
                continue
            group = groups.get((kind, content_key))
            if group is None:
                text = atom_row_text(kind, row)
                group = groups[(kind, content_key)] = _AtomGroup(
                    kind=kind, content_key=content_key, text=text, searchable=_searchable_text(row, text)
                )
            group.atom_ids.append(atom_id)
            group.rows[atom_id] = row
            for ref in row.get("source_refs", []) or []:
                if ref and str(ref) not in group.source_refs:
                    group.source_refs.append(str(ref))
    return groups


def find_atom_rows(project_root: Path, kind: str, atom_ids: list[str]) -> list[dict[str, Any]]:
    wanted = set(atom_ids)
    return [row for row in load_atom_rows(project_root, kind) or [] if str(row.get("atom_id") or "") in wanted]


def load_atom_rows(project_root: Path, kind: str) -> list[dict[str, Any]] | None:
    relative = ATOM_SOURCE_PATHS.get(kind)
    if relative is None:
        raise ValueError(f"Unknown atom kind: {kind!r}")
    path = project_root / relative
    if not path.exists() or not is_safe_project_artifact_path(path, project_root, "data", "atoms"):
        return None
    return load_jsonl_dicts(path)


def atom_row_text(kind: str, row: dict) -> str:
    text = row.get(_ATOM_TEXT_FIELDS[kind])
    return text.strip() if isinstance(text, str) else ""


def verified_atom_key(kind: str, row: dict) -> str | None:
    """Allow legacy rows without a key, but never join a changed statement to the old evidence."""
    text = atom_row_text(kind, row)
    if not text:
        return None
    actual = atom_content_key(kind, text)
    return actual if row.get("content_key") in (None, "", actual) else None


def _atom_digest(row: dict) -> str:
    # Refreshing observation timestamps does not change the statement or its evidence.
    content = {key: value for key, value in row.items() if key not in {"first_seen", "last_seen"}}
    return sha256(json_search_text(content).encode("utf-8")).hexdigest()


def matching_atom_rows(project_root: Path, payload: dict) -> list[dict[str, Any]]:
    kind = str(payload.get("atom_kind", ""))
    rows = find_atom_rows(project_root, kind, [str(item) for item in payload.get("atom_ids", [])])
    key = payload.get("content_key")
    digests = payload.get("atom_digests")
    return [
        row for row in rows
        if key and verified_atom_key(kind, row) == key
        and (not isinstance(digests, dict) or digests.get(str(row.get("atom_id"))) == _atom_digest(row))
    ]


def is_current_indexed_atom(hit: RetrievalHit, groups: dict[tuple[str, str], _AtomGroup]) -> bool:
    payload = decode_hit_id(hit.hit_id)
    group = groups.get((payload.get("atom_kind"), payload.get("content_key")))
    if group is None:
        return False
    current, body = atom_group_document(group)
    # Existing FTS rows predate the record fingerprints but already carry the statement and refs.
    if "atom_digests" not in payload:
        current.pop("atom_digests")
    return current == payload and hit.search_text == body


def load_jsonl_dicts(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _searchable_text(row: dict[str, Any], text: str) -> str:
    extra = [str(row.get(key) or "") for key in ("definition", "description", "type")]
    aliases = [str(alias) for alias in row.get("aliases", []) or []]
    return " ".join(part for part in [text, *extra, *aliases] if part)


def atom_group_document(group: _AtomGroup) -> tuple[dict[str, Any], str]:
    """The expandable hit payload of an atom group and the text indexed for it."""

    atom_refs = [f"{group.kind}:{atom_id}" for atom_id in group.atom_ids]
    payload = {
        "source_type": "atom",
        "source_path": ATOM_SOURCE_PATHS[group.kind],
        "atom_kind": group.kind,
        "content_key": group.content_key,
        "atom_ids": group.atom_ids,
        "atom_digests": group.atom_digests,
        "title": f"{group.kind}: {group.text[:80]}",
        "provenance": [*atom_refs, *group.source_refs],
    }
    return payload, group.searchable


def atom_group_snippet(group_text: str, source_refs: list[str], occurrences: int, terms: list[str]) -> str:
    preview = ", ".join(source_refs[:EVIDENCE_PREVIEW])
    if len(source_refs) > EVIDENCE_PREVIEW:
        preview += f", +{len(source_refs) - EVIDENCE_PREVIEW} more"
    return f"{make_snippet(group_text, terms)} [evidence: {preview or 'none'}; seen {occurrences}x]"


def _group_hit(group: _AtomGroup, *, terms: list[str], score: float) -> RetrievalHit:
    payload, _ = atom_group_document(group)
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type="atom",
        source_path=payload["source_path"],
        title=payload["title"],
        snippet=atom_group_snippet(group.text, group.source_refs, len(group.atom_ids), terms),
        score=score,
        provenance=payload["provenance"],
    )
