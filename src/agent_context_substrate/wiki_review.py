"""Read-only correction propagation and actionable compile review records.

Only lifecycle events whose fold reports ``approved`` invalidate evidence. A whole
page is withheld while an affected sentence awaits recompilation; raw notes and
backups remain available for audit.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from .atom_lifecycle import compute_atom_state, lifecycle_ledger_path
from .paths import HarnessPaths
from .retrieval_atoms import find_atom_rows
from .wiki_evidence import Note, TopicEvidence, page_id
from .wiki_pages import collect_durable_wiki_pages


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


def _matches(text: str, target: str, refs: list[str]) -> bool:
    normalized = _key(target)
    return bool(normalized and normalized in _key(text)) or any(
        re.search(re.escape(ref) + r"(?![\w.-])", text) for ref in refs
    )


def _affected_refs(paths, event, entry):
    refs = entry.ref_ids() if entry else [f"{event.target_kind}:{i}" for i in event.target_atom_ids]
    ids = entry.atom_ids if entry else event.target_atom_ids
    for atom in find_atom_rows(paths.project_root, event.target_kind, ids):
        if atom.get("session_id"):
            refs.extend(f"session:{atom['session_id']}#message={mid}" for mid in atom.get("evidence_message_ids") or [])
    return refs


def _approved(paths: HarnessPaths):
    if not lifecycle_ledger_path(paths).is_file():
        return []
    state = compute_atom_state(paths)
    return [
        (event, state.atoms.get(event.target_key))
        for event_id, event in state.events.items()
        if state.event_status.get(event_id) == "approved"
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


def correction_impacts(paths: HarnessPaths) -> list[dict[str, Any]]:
    """Affected page sections with old and new sources for review; never writes."""
    approved = _approved(paths)
    if not approved:
        return []
    impacts: list[dict[str, Any]] = []
    for path in collect_durable_wiki_pages(paths.wiki_root):
        text = path.read_text(encoding="utf-8")
        lineage_path = paths.data_dir / "wiki_compile" / "published-sources" / f"{page_id(path.stem)}.json"
        lineage = json.loads(lineage_path.read_text(encoding="utf-8")) if lineage_path.is_file() else {}
        for event, entry in approved:
            refs = _affected_refs(paths, event, entry)
            target = event.target_text or (entry.text if entry else "")
            sections: set[str] = set()
            heading = "preamble"
            for line in text.splitlines():
                if line.startswith("## "):
                    heading = line[3:].strip()
                if _matches(line, target, refs):
                    sections.add(heading)
            for claim in (
                lineage.get("claim_sources", []) if event.event_id not in lineage.get("revision_events", []) else []
            ):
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


def stale_wiki_pages(paths: HarnessPaths) -> set[Path]:
    return {Path(item["page"]) for item in correction_impacts(paths)}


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
