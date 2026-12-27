"""Read-only correction propagation and actionable compile review records.

Only lifecycle events whose fold reports ``approved`` invalidate evidence. A whole
page is withheld while an affected sentence awaits recompilation; raw notes and
backups remain available for audit.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import json
from pathlib import Path
import re
from typing import Any

from .atom_lifecycle import (
    INACTIVE_ATOM_STATUSES, REVISABLE_ATOM_FILES, atom_row_sources, compute_atom_state, lifecycle_ledger_path,
)
from .atoms import normalize_atom_text
from .paths import HarnessPaths
from .retrieval_atoms import ATOM_SOURCE_PATHS, find_atom_rows
from .wiki_evidence import Note, TopicEvidence, page_id
from .wiki_pages import collect_durable_wiki_pages


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


def _matches(text: str, target: str, refs: list[str]) -> bool:
    normalized = _key(target)
    return bool(normalized and normalized in _key(text)) or any(
        re.search(re.escape(ref) + r"(?![\w.-])", text) for ref in refs
    )


def _affected_refs(paths, event, entry, allow_path=None):
    refs = entry.ref_ids() if entry else [f"{event.target_kind}:{i}" for i in event.target_atom_ids]
    ids = entry.atom_ids if entry else event.target_atom_ids
    if entry and entry.introduced_by:
        refs.append(f"atom-revision:{entry.introduced_by}")
    # The withdrawal's evidence must survive a rebuild. Packet-local ordinals
    # may already point at a different claim when a wiki page is read.
    for source in event.target_sources or ():
        refs.extend(f"session:{source.session_id}#message={mid}" for mid in source.message_ids)
    atom_path = ATOM_SOURCE_PATHS.get(event.target_kind)
    if allow_path and (not atom_path or not allow_path(paths.project_root / atom_path, paths.project_root)):
        return refs
    for atom in find_atom_rows(paths.project_root, event.target_kind, ids):
        target = event.target_text or (entry.text if entry else "")
        if target and normalize_atom_text(str(atom.get("text", ""))) != normalize_atom_text(target):
            continue
        for source in atom_row_sources(atom):
            refs.extend(f"session:{source.session_id}#message={mid}" for mid in source.message_ids)
    return list(dict.fromkeys(refs))


def _approved(paths: HarnessPaths, allow_path=None, *, as_of: str | None = None):
    ledger = lifecycle_ledger_path(paths)
    if allow_path and not allow_path(ledger, paths.project_root):
        return []
    if not ledger.is_file():
        return []
    if allow_path and any(
        not allow_path(ledger.parent / filename, paths.project_root) for filename in REVISABLE_ATOM_FILES.values()
    ):
        return []
    state = compute_atom_state(paths, as_of=as_of)
    return [
        (event, state.atoms.get(event.target_key))
        for event_id, event in state.events.items()
        if state.event_status.get(event_id) == "approved"
        and state.status_of(event.target_key) in INACTIVE_ATOM_STATUSES
    ]


def reconcile_evidence(paths: HarnessPaths, evidence: TopicEvidence) -> TopicEvidence:
    """Remove invalidated notes and add reviewed replacements, once per event.

    A replacement is attributed to its explicit review event and evidence refs;
    it is not presented as a quotation from an unmodified conversation.
    """
    for event, entry in _approved(paths):
        refs = _affected_refs(paths, event, entry)
        affected = [
            note
            for note in evidence.notes
            if f"atom-revision:{event.event_id}" not in note.refs
            and _matches(
                note.fact + "\n" + note.quote + "\n" + " ".join(note.refs),
                event.target_text or (entry.text if entry else ""),
                refs,
            )
        ]
        if not affected:
            continue
        number = max((note.number for note in evidence.notes), default=0) + 1
        evidence.notes = [note for note in evidence.notes if note not in affected]
        if (
            event.kind == "revise"
            and event.new_text
            and not any(f"atom-revision:{event.event_id}" in note.refs for note in evidence.notes)
        ):
            evidence.notes.append(
                Note(
                    number,
                    event.new_text,
                    event.new_text,
                    f"Approved correction {event.event_id}: {event.new_text}",
                    event.event_time[:10],
                    event.source_kind,
                    f"revision:{event.event_id}",
                    "durable",
                    [f"atom-revision:{event.event_id}", *event.evidence_refs],
                )
            )
        if event.event_id not in evidence.revision_events:
            evidence.revision_events.append(event.event_id)
    return evidence


def correction_impacts(
    paths: HarnessPaths,
    *,
    pages: Iterable[Path] | None = None,
    allow_path: Callable[[Path, Path], bool] | None = None,
    as_of: str | None = None,
) -> list[dict[str, Any]]:
    """Affected page sections with old and new sources for review; never writes."""
    approved = _approved(paths, allow_path, as_of=as_of)
    if not approved:
        return []
    impacts: list[dict[str, Any]] = []
    references = [(event, entry, _affected_refs(paths, event, entry, allow_path)) for event, entry in approved]
    for path in pages if pages is not None else collect_durable_wiki_pages(paths.wiki_root):
        if allow_path and not allow_path(path, paths.wiki_root):
            continue
        text = path.read_text(encoding="utf-8")
        lineage_path = paths.data_dir / "wiki_compile" / "published-sources" / f"{page_id(path.stem)}.json"
        permitted = allow_path is None or allow_path(lineage_path, paths.project_root)
        lineage = json.loads(lineage_path.read_text(encoding="utf-8")) if permitted and lineage_path.is_file() else {}
        for event, entry, refs in references:
            target = event.target_text or (entry.text if entry else "")
            reconciled = event.event_id in lineage.get("revision_events", [])
            sections: set[str] = set()
            heading = "preamble"
            for line in text.splitlines():
                if line.startswith("## "):
                    heading = line[3:].strip()
                if reconciled and event.new_text:
                    # A reviewed replacement can quote the former rule.
                    # Exempt only that complete line, not later text edits.
                    statement = re.sub(r"(?:\[\^[^\]\n]+\])+\s*$", "", line.strip().removeprefix("> "))
                    if normalize_atom_text(statement) == normalize_atom_text(event.new_text):
                        continue
                if _matches(line, target, refs):
                    sections.add(heading)
            for claim in lineage.get("claim_sources", []) if not reconciled else []:
                source_text = json.dumps(claim, ensure_ascii=False)
                if _matches(source_text, target, refs):
                    sections.add(str(claim.get("section") or "summary"))
            if sections:
                impacts.append(
                    {
                        "page": str(path.resolve()),
                        "sections": sorted(sections),
                        "event_id": event.event_id,
                        "reason": event.kind,
                        "old_refs": refs,
                        "new_refs": event.evidence_refs,
                        "old_text": target,
                        "new_text": event.new_text,
                    }
                )
    return impacts


def stale_wiki_pages(paths: HarnessPaths, *, as_of: str | None = None) -> set[Path]:
    stale = {Path(item["page"]) for item in correction_impacts(paths, as_of=as_of)}
    if not as_of or not lifecycle_ledger_path(paths).is_file():
        return stale
    # This is an approval-time filter over the files that still exist. Do not
    # present a subsequently compiled replacement as an earlier snapshot.
    cutoff = compute_atom_state(paths, as_of=as_of)
    current = compute_atom_state(paths)
    future = {
        key: event for key, event in current.events.items()
        if current.event_status[key] == "approved" and cutoff.event_status.get(key) != "approved"
    }
    if future:
        for path in collect_durable_wiki_pages(paths.wiki_root):
            lineage_path = paths.data_dir / "wiki_compile" / "published-sources" / f"{page_id(path.stem)}.json"
            lineage = json.loads(lineage_path.read_text(encoding="utf-8")) if lineage_path.is_file() else {}
            text = path.read_text(encoding="utf-8")
            if future.keys() & set(lineage.get("revision_events", [])) or any(
                _matches(text, event.new_text if event.new_key not in cutoff.atoms else "", [f"atom-revision:{key}"])
                for key, event in future.items()
            ):
                stale.add(path.resolve())
    return stale


def draft_correction_conflicts(paths: HarnessPaths, draft) -> list[str]:
    """New approved corrections invalidate an already built draft before publishing."""
    text = draft.body + json.dumps(draft.claim_sources, ensure_ascii=False)
    return [
        event.event_id
        for event, entry in _approved(paths)
        if event.event_id not in draft.revision_events
        and _matches(text, event.target_text or (entry.text if entry else ""), _affected_refs(paths, event, entry))
    ]


def compile_review_items(paths: HarnessPaths) -> list[dict[str, Any]]:
    """Machine-readable compile review reasons, with evidence on the local machine."""
    items = [
        {"route": "compile", **impact, "change": impact["reason"], "reason": "stale_evidence", "status": "pending"}
        for impact in correction_impacts(paths)
    ]
    directory = paths.data_dir / "wiki_compile"
    for path in sorted((directory / "drafts").glob("*.json")):
        draft = json.loads(path.read_text(encoding="utf-8"))
        removed = draft.get("removed", [])
        if removed:
            items.append(
                {
                    "route": "compile",
                    "page": draft.get("page"),
                    "status": "pending",
                    "reason": "judge_failure"
                    if any(r.get("verdict") == "unchecked" for r in removed)
                    else "insufficient_evidence",
                    "created_at": draft.get("built_at", ""),
                    "removed_count": len(removed),
                    "conflicts": [r for r in removed if r.get("verdict") == "conflict"],
                }
            )
    for path in sorted((directory / "issues").glob("*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        if item.get("status") != "resolved":
            items.append({"route": "compile", **item})
    return items
