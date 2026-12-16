"""Atoms as a knowledge-mode retrieval source (issue #11, B1).

Atoms with the same ``content_key`` (the same normalized statement extracted from
several sessions) collapse into one hit whose provenance lists every atom id and every
source ref, so the caller sees one answer with all of its evidence instead of N copies.
Lifecycle filtering (superseded/retracted/tombstoned) happens in ``search_knowledge``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import json

from .atoms import atom_content_key
from .retrieval_ids import encode_hit_id
from .retrieval_scoring import make_snippet, score_text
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
EVIDENCE_PREVIEW = 3


@dataclass
class _AtomGroup:
    kind: str
    content_key: str
    text: str
    searchable: str
    atom_ids: list[str] = field(default_factory=list)
    source_refs: list[str] = field(default_factory=list)


def search_atoms(terms: list[str], project_root: Path) -> list[RetrievalHit]:
    hits: list[RetrievalHit] = []
    for group in load_atom_groups(project_root).values():
        score = score_text(group.searchable, terms)
        if score <= 0:
            continue
        hits.append(_group_hit(group, terms=terms, score=score))
    return hits


def load_atom_groups(project_root: Path) -> dict[tuple[str, str], _AtomGroup]:
    groups: dict[tuple[str, str], _AtomGroup] = {}
    atoms_dir = project_root / "data" / "atoms"
    for filename, kind, text_field in ATOM_SOURCES:
        path = atoms_dir / filename
        if not path.exists() or not is_safe_project_artifact_path(path, project_root, "data", "atoms"):
            continue
        for row in load_jsonl_dicts(path):
            atom_id = str(row.get("atom_id") or "")
            text = str(row.get(text_field) or "").strip()
            if not atom_id or not text:
                continue
            content_key = str(row.get("content_key") or "") or atom_content_key(kind, text)
            group = groups.get((kind, content_key))
            if group is None:
                group = groups[(kind, content_key)] = _AtomGroup(
                    kind=kind, content_key=content_key, text=text, searchable=_searchable_text(row, text)
                )
            group.atom_ids.append(atom_id)
            for ref in row.get("source_refs", []) or []:
                if ref and str(ref) not in group.source_refs:
                    group.source_refs.append(str(ref))
    return groups


def find_atom_rows(project_root: Path, kind: str, atom_ids: list[str]) -> list[dict[str, Any]]:
    relative = ATOM_SOURCE_PATHS.get(kind)
    if relative is None:
        raise ValueError(f"Unknown atom kind: {kind!r}")
    path = project_root / relative
    if not path.exists() or not is_safe_project_artifact_path(path, project_root, "data", "atoms"):
        return []
    wanted = set(atom_ids)
    return [row for row in load_jsonl_dicts(path) if str(row.get("atom_id") or "") in wanted]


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
