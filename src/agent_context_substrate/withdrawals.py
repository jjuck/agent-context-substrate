"""Session and message provenance of statements retired by a reviewed correction."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path

from .artifact_archive import ARCHIVE_READ_ERRORS, archive_path_for, artifact_exists, read_resolved_artifact_text
from .atom_lifecycle import (
    INACTIVE_ATOM_STATUSES,
    REVISABLE_ATOM_FILES,
    AtomRevisionEvent,
    AtomSource,
    atom_row_sources,
    fold_lifecycle,
    group_revisable_atoms,
    inactive_refs_from_state,
    load_lifecycle_records,
    revisable_rows_by_key,
    sources_from_refs,
)
from .atoms import atom_content_key, extract_claim_atoms, extract_decision_atoms, normalize_atom_text
from .models import MicroSummaryV2, RawSessionReference
from .paths import HarnessPaths
from .retrieval_atoms import load_atom_rows
from .safe_paths import is_safe_project_artifact_path, safe_child_path

_RAW_EXPORT_DIRS = {"codex": ("raw", "codex"), "claude-code": ("raw", "claude"), "hermes": ()}


@dataclass(frozen=True)
class WithdrawnSession:
    message_ids: frozenset[int]
    texts: tuple[str, ...]
    rows: list[tuple[str, list[int]]]
    replacements: tuple[tuple[int, str], ...] = ()
    corrected_rows: tuple[tuple[int, str], ...] = ()

    def stamp_payload(self):
        """Invalidate projections that predate checks across adjacent messages."""
        return "source-rows-v2", self.rows, self.replacements, self.corrected_rows

    def confirms_correction(self, root: Path, session: str, ids: set[int]) -> bool:
        """A short extract cannot by itself certify the complete corrected row."""
        from .wiki_evidence import finalized_exports

        if not ids or not ids <= {mid for mid, _ in self.corrected_rows}:
            return False
        try:
            exports = finalized_exports(root, only_session=session)
            if not exports:
                return False
            path = exports[0][1]
            actual = path if path.is_file() else archive_path_for(path)
            if not is_safe_project_artifact_path(actual, root, "data", "exports"):
                return False
            raw = json.loads(read_resolved_artifact_text(actual))
            if raw["session"]["id"] != session:
                return False
            records = [(row.get("id"), str(row.get("content") or "")) for row in raw["messages"]]
            return ids <= {mid for mid, _ in records if type(mid) is int} and ids.isdisjoint(self.hidden_ids(records))
        except (*ARCHIVE_READ_ERRORS, ValueError, AttributeError, KeyError, TypeError):
            return False

    def matches_text(self, text: str) -> bool:
        normalized = normalize_atom_text(text)
        return any(withdrawn in normalized for withdrawn in self.texts)

    def crossing_rows(self, rows: Sequence[str]) -> set[int]:
        """Find a withdrawn statement copied across two or more adjacent rows.

        Single-row matches still need their own ID check. Joining everything
        and testing once would discard an explicitly approved replacement.
        """
        if len(rows) < 2 or not self.texts:
            return set()
        parts = [(idx, part) for idx, row in enumerate(rows) if (part := normalize_atom_text(row))]
        joined = " ".join(part for _, part in parts)
        ends = []
        offset = -1
        for _, part in parts:
            offset += len(part) + 1
            ends.append(offset)
        hidden = set()
        for phrase in self.texts:
            start = joined.find(phrase)
            while start >= 0:
                first = bisect_right(ends, start)
                last = bisect_left(ends, start + len(phrase))
                if first < last:
                    hidden.update(parts[i][0] for i in range(first, last + 1))
                start = joined.find(phrase, start + 1)
        return hidden

    def hidden_ids(self, rows: Iterable[tuple[int | None, str]]) -> set[int | None]:
        """Hide all pieces of a message if any part or a spanning copy was retired."""
        rows = list(rows)
        hidden = {mid for mid, text in rows if self.blocks((mid,), text)}
        hidden.update(rows[i][0] for i in self.crossing_rows([text for _, text in rows]))
        # Multiple chunks with one ID can also split a word. A single
        # approved excerpt is never the whole message in that case.
        fragments: dict[int | None, list[str]] = {}
        for mid, text in rows:
            fragments.setdefault(mid, []).append(text)
        for mid, parts in fragments.items():
            if len(parts) > 1 and (mid in self.message_ids or self.matches_text("".join(parts))):
                hidden.add(mid)
        return hidden

    def blocks(self, message_ids: Iterable[int], text: str) -> bool:
        ids = {mid for mid in message_ids if type(mid) is int}
        # An unaddressed summary can paraphrase a withdrawal from anywhere in the
        # affected session, so suppress candidates without usable message IDs.
        if not ids:
            return True
        if not self.message_ids.isdisjoint(ids):
            # A reviewed correction can point to the same message as a
            # previous extraction. Allow only the entire approved text from
            # that one ID. A quote or a mixed passage stays withdrawn.
            return len(ids) != 1 or (next(iter(ids)), text) not in self.corrected_rows
        if not self.matches_text(text):
            return False
        # "Prohibited: <old rule>" legitimately quotes a former rule. Trust
        # only the exact, approved replacement at its own raw message ID.
        normalized = normalize_atom_text(text)
        return not all((mid, normalized) in self.replacements for mid in ids)


def withdrawn_sources(paths: HarnessPaths, *, as_of: str | None = None) -> dict[str, WithdrawnSession]:
    return reviewed_evidence(paths, as_of=as_of)[0]


def reviewed_evidence(
    paths: HarnessPaths, *, as_of: str | None = None, sources: dict[str, list[dict] | None] | None = None,
) -> tuple[dict[str, WithdrawnSession], set[str]]:
    """Resolve effective withdrawals with one ledger and atom-file read per call.

    Legacy events can use surviving atom rows or a packet and raw session that
    independently verify the atom's original provenance.
    """
    records = load_lifecycle_records(paths)
    if not any(record.get("record") == "review" and record.get("decision") == "approved" for record in records):
        return {}, set()
    # Scoped search may only have loaded linked kinds. An approved correction
    # to a different kind can still retire an unlinked passage from that session.
    sources = sources or {}
    atom_rows = revisable_rows_by_key({
        kind: sources[kind] if kind in sources else load_atom_rows(paths.project_root, kind)
        for kind in REVISABLE_ATOM_FILES
    })
    base = group_revisable_atoms(atom_rows)
    state = fold_lifecycle(base, records, as_of=as_of)
    hidden = inactive_refs_from_state(state, current=fold_lifecycle(base, records) if as_of else None)
    inactive = {key for key, entry in state.atoms.items() if entry.status in INACTIVE_ATOM_STATUSES}
    if not inactive:
        return {}, hidden

    sessions: dict[str, dict[str, set[int]]] = {}
    replacements: dict[str, set[tuple[int, str]]] = {}
    corrections: dict[str, set[tuple[int, str, str]]] = {}
    target_texts: dict[tuple[str, str], set[str]] = {}
    legacy_events: list[tuple[AtomRevisionEvent, str]] = []
    for event_id, event in state.events.items():
        if state.event_status[event_id] != "approved":
            continue
        if event.target_key in inactive:
            text = normalize_atom_text(event.target_text)
            target_texts.setdefault((event.target_kind, event.target_key), set()).add(text)
            for source in event.target_sources or ():
                sessions.setdefault(source.session_id, {}).setdefault(text, set()).update(source.message_ids)
            if event.target_sources is None and event.target_atom_ids and text:
                legacy_events.append((event, text))
        if event.kind == "revise" and event.new_key in inactive:
            # This earlier event is the source for its replacement. Its evidence
            # only becomes withdrawn once that replacement is itself inactive.
            text = normalize_atom_text(event.new_text)
            for session_id, ids in sources_from_refs(event.evidence_refs).items():
                sessions.setdefault(session_id, {}).setdefault(text, set()).update(ids)
        elif event.kind == "revise" and event.new_text:
            text = normalize_atom_text(event.new_text)
            original = event.target_text or state.atoms[event.target_key].text
            for session_id, ids in sources_from_refs(event.evidence_refs).items():
                replacements.setdefault(session_id, set()).update((mid, text) for mid in ids)
                if (len(ids) == 1 and event.target_key in inactive and original
                        and atom_content_key(event.target_kind, original) == event.target_key
                        and atom_content_key(event.target_kind, event.new_text) == event.new_key):
                    corrections.setdefault(session_id, set()).add(
                        (next(iter(ids)), normalize_atom_text(original), event.new_text)
                    )

    for (kind, key), expected_texts in target_texts.items():
        for row in atom_rows.get((kind, key), ()):
            text = normalize_atom_text(str(row["text"]))
            # Old event records sometimes have no target text. Require a
            # canonical content key in that case, since atom IDs can be reused.
            if not (text and text in expected_texts) and (
                "" not in expected_texts or atom_content_key(kind, str(row["text"])) != key
            ):
                continue
            for source in atom_row_sources(row):
                sessions.setdefault(source.session_id, {}).setdefault(text, set()).update(source.message_ids)

    # A new row can reuse a packet ordinal without representing the original
    # claim. Resolve legacy provenance by content and source, even if that
    # ordinal appears in the current extraction.
    for event, text in legacy_events:
        for atom_id in set(event.target_atom_ids):
            source = _legacy_packet_source(paths, event, atom_id, text)
            if source:
                sessions.setdefault(source.session_id, {}).setdefault(text, set()).update(source.message_ids)

    return {
        session_id: WithdrawnSession(
            message_ids=frozenset(mid for ids in texts.values() for mid in ids),
            texts=tuple(sorted(text for text in texts if text)),
            rows=[(text, sorted(ids)) for text, ids in sorted(texts.items())],
            replacements=tuple(sorted(
                (mid, content) for mid, content in replacements.get(session_id, ())
                if any(text and text in content for text in texts)
            )),
            corrected_rows=tuple(sorted({
                (mid, content) for mid, original, content in corrections.get(session_id, ())
                if original and mid in texts.get(original, ())
                and not any(text and text in normalize_atom_text(content) for text in texts)
            })),
        )
        for session_id, texts in sorted(sessions.items())
    }, hidden


def _legacy_packet_source(
    paths: HarnessPaths, event: AtomRevisionEvent, atom_id: str, text: str,
) -> AtomSource | None:
    """Use a packet ID only as an artifact address and verify the original atom."""
    packet_id, separator, _ = atom_id.rpartition(f"-{event.target_kind}-")
    if not separator or atom_content_key(event.target_kind, event.target_text) != event.target_key:
        return None
    extractor = {"claim": extract_claim_atoms, "decision": extract_decision_atoms}.get(event.target_kind)
    if extractor is None:
        return None
    try:
        summary_path = safe_child_path(paths.exports_dir / "summaries", f"{packet_id}-micro-v2", ".json")
        if not is_safe_project_artifact_path(summary_path, paths.project_root, "data", "exports", "summaries"):
            return None
        micro = MicroSummaryV2.from_dict(json.loads(summary_path.read_text(encoding="utf-8")))
        source = micro.provenance
        if (
            not source
            or source.session_id != micro.session_id
            or micro.micro_id != f"{packet_id}-micro-1"
            or any(type(mid) is not int for mid in source.message_ids)
        ):
            return None
        if not micro.metadata or not _predates_proposal(micro.metadata.created_at, event.ingested_at):
            return None
        matches = [
            atom for atom in extractor(packet_id=packet_id, micro_summaries=[micro])
            if atom.content_key == event.target_key and normalize_atom_text(atom.text) == text
        ]
        if len(matches) != 1 or matches[0].atom_id != atom_id:
            return None
        ids = set(matches[0].evidence_message_ids)
        if not ids or not ids <= set(micro.message_ids) or not ids <= set(source.message_ids):
            return None
        if _verified_raw_ids(paths, source, ids):
            return AtomSource(micro.session_id, tuple(sorted(ids)))
    except (*ARCHIVE_READ_ERRORS, AttributeError, KeyError, TypeError, ValueError):
        # A missing, malformed or replaced artifact cannot identify the original atom.
        return None
    return None


def _predates_proposal(created_at: str, ingested_at: str) -> bool:
    created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    ingested = datetime.fromisoformat(ingested_at.replace("Z", "+00:00"))
    return created.tzinfo is not None and ingested.tzinfo is not None and created <= ingested


def _verified_raw_ids(paths: HarnessPaths, source: RawSessionReference, evidence_ids: set[int]) -> bool:
    if not isinstance(source.source, str) or source.source in {"", "unknown"}:
        return False
    adapter = source.source if source.source in {"codex", "claude-code"} else "hermes"
    exports = {
        kind: safe_child_path(paths.exports_dir.joinpath(*parts), source.session_id, ".json")
        for kind, parts in _RAW_EXPORT_DIRS.items()
    }
    if {kind for kind, path in exports.items() if artifact_exists(path)} != {adapter}:
        return False
    path = exports[adapter]
    actual = path if path.is_file() else archive_path_for(path)
    if not is_safe_project_artifact_path(actual, paths.project_root, "data", "exports", *_RAW_EXPORT_DIRS[adapter]):
        return False
    raw = json.loads(read_resolved_artifact_text(actual))
    header = raw["session"]
    raw_ids = [message["id"] for message in raw["messages"]]
    return (
        header["id"] == source.session_id
        and header["source"] == source.source
        and all(type(mid) is int for mid in raw_ids)
        and len(raw_ids) == len(set(raw_ids))
        and evidence_ids <= set(raw_ids)
    )
