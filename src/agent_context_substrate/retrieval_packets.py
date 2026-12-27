from __future__ import annotations

from pathlib import Path
import hashlib
import json
import re

from .artifact_archive import ARCHIVE_READ_ERRORS, open_artifact
from .models import ContextPacket, MicroSummary, RawSessionReference, UnitSummary
from .retrieval_ids import encode_hit_id
from .retrieval_scoring import evidence_time, make_snippet, score_text
from .paths import HarnessPaths
from .retrieval_sources import load_context_packet
from .retrieval_types import RetrievalHit
from .safe_paths import safe_project_artifacts
from .session_bundle import SessionBundle
from .session_start import _read_session_header
from .setting_revisions import selected_target
from .turn_summaries import summarize_turns
from .wiki_evidence import export_stamp, finalized_exports
from .withdrawals import WithdrawnSession, withdrawn_sources
from .workspace_evidence import WorkspaceFilter, workspace_key


_PACKET_PREFIX = ("data", "exports", "context_packets")
_AUTO_RECOVERY = re.compile(
    r"Recover (?:Codex thread|Claude Code session) \S+ without replaying the full raw transcript\."
)


def turn_digest(summary: MicroSummary) -> str:
    return hashlib.sha256(json.dumps(summary.to_dict(), sort_keys=True).encode()).hexdigest()


class WorkspaceTurns:
    """Bind one search or expansion to exact, reproducible single-session extracts."""

    def __init__(self, root: Path, scope: WorkspaceFilter, *, session: str | None = None) -> None:
        self.scope = scope
        self.root = root
        self.exports = {sid: (path, stamp) for sid, path, _, stamp in finalized_exports(root, only_session=session)}
        self._accepted_digests: dict[str, bytes] = {}

    def unchanged(self, sessions: set[str]) -> bool:
        """The ledger and exports may have changed while another packet was ranked."""
        if not sessions:
            return True
        only = next(iter(sessions)) if len(sessions) == 1 else None
        current = {
            sid: (path, stamp)
            for sid, path, _, stamp in finalized_exports(self.root, only_session=only) if sid in sessions
        }
        for sid in sessions:
            if sid not in current or current[sid] != self.exports.get(sid) or sid not in self._accepted_digests:
                return False
            path, stamp = current[sid]
            try:
                with open_artifact(path) as handle:
                    digest = hashlib.file_digest(handle, "sha256").digest()
            except ARCHIVE_READ_ERRORS:
                return False
            if digest != self._accepted_digests[sid] or export_stamp(path) != stamp:
                return False
        return True

    def accepts(self, packet: ContextPacket) -> bool:
        if not packet.turn_summaries:
            return False
        session = packet.turn_summaries[0].session_id
        if not isinstance(session, str) or session not in self.exports or any(
            item.session_id != session
            for group in (packet.turn_summaries, packet.unit_summaries, packet.micro_summaries, packet.raw_pointers)
            for item in group
        ):
            return False
        path, stamp = self.exports[session]
        if not self.scope.matches(session, path):
            return False
        # A packet may predate a workspace move or contain borrowed text.
        # Do not rely on its basename hash, title, or self-reported provenance.
        try:
            with open_artifact(path) as handle:
                source = handle.read()
            raw = json.loads(source)
            if not isinstance(raw, dict) or not self.scope.matches_header(session, raw.get("session")):
                return False
            current = summarize_turns(SessionBundle.from_raw_bundle(raw), packet.packet_id)
            if current != packet.turn_summaries or export_stamp(path) != stamp:
                return False
            # Bind the verified header and all accepted turns to the bytes
            # read above. A file can be replaced without changing its stamp.
            digest = hashlib.sha256(source).digest()
            return self._accepted_digests.setdefault(session, digest) == digest
        except (AttributeError, TypeError, KeyError, ValueError, RecursionError, *ARCHIVE_READ_ERRORS):
            return False


def turn_is_current(turn: MicroSummary, retired: dict[str, WithdrawnSession], project_root: Path) -> bool:
    source = retired.get(turn.session_id)
    if source is None:
        return True
    ids = turn.message_ids
    # summarize_turns records the request first, the selected source IDs on
    # each line, and the same request ID in the stable turn identifier.
    scoped = bool(
        ids and turn.micro_id.endswith(f"-turn-{ids[0]}") and turn.provenance
        and turn.provenance.session_id == turn.session_id and turn.provenance.message_ids == ids
    )
    if source.blocks(ids[:1] if scoped else ids, turn.request or ""):
        return False
    excerpts = [turn.request or ""]
    addressed = set(ids[:1]) if scoped else set()
    for line in turn.summary.splitlines():
        marked = re.fullmatch(r"\[(-?\d{1,20})\] (.+)", line)
        if marked and int(marked[1]) in ids:
            evidence_ids, text = [int(marked[1])], marked[2]
            addressed.update(evidence_ids)
        else:
            evidence_ids, text = ids, line
        if source.blocks(evidence_ids, text):
            return False
        excerpts.append(text)
    overlapping = set(source.message_ids.intersection(ids))
    if overlapping and (not scoped or overlapping - addressed
                        or not source.confirms_correction(project_root, turn.session_id, overlapping)):
        return False
    return not source.crossing_rows(excerpts)


def packet_is_current(packet: ContextPacket, retired: dict[str, WithdrawnSession]) -> bool:
    """Legacy summary hits expand to the whole packet, including all sibling summaries."""
    if not retired:
        return True
    return not any(
        item.session_id in retired
        for group in (packet.raw_pointers, packet.unit_summaries, packet.micro_summaries, packet.turn_summaries)
        for item in group
    )


def packet_address(packet: ContextPacket, rel_path: str, *, recovery: bool = False) -> dict:
    return {
        "source_type": "recovery_packet" if recovery else "packet",
        "source_path": rel_path,
        "packet_id": packet.packet_id,
        "title": packet.task_title,
        "provenance": [format_pointer(pointer) for pointer in packet.raw_pointers],
    }


def _summary_title(summary: UnitSummary | MicroSummary) -> str:
    if isinstance(summary, UnitSummary):
        return summary.title
    return summary.request or summary.summary[:80] or summary.micro_id


def summary_address(packet: ContextPacket, rel_path: str, summary: UnitSummary | MicroSummary) -> dict:
    unit = isinstance(summary, UnitSummary)
    return {
        "source_type": "unit_summary" if unit else "micro_summary",
        "source_path": rel_path,
        "packet_id": packet.packet_id,
        "item_id": summary.unit_id if unit else summary.micro_id,
        "title": _summary_title(summary),
        "provenance": [format_pointer(summary.provenance)] if summary.provenance else [],
    }


def verify_packet_address(packet: ContextPacket, payload: dict) -> None:
    """Reject an older heading or references after a packet is regenerated in place."""
    kind, path = payload["source_type"], payload["source_path"]
    if kind in {"packet", "recovery_packet"}:
        current = packet_address(packet, path, recovery=kind == "recovery_packet")
    else:
        key = payload.get("item_id")
        if kind == "unit_summary":
            matches = [unit for unit in packet.unit_summaries if unit.unit_id == key]
        else:
            matches = [micro for micro in packet.micro_summaries if micro.micro_id == key]
        if len(matches) != 1:
            raise ValueError("Summary is missing or ambiguous. Search again.")
        current = summary_address(packet, path, matches[0])
    if payload != current:
        raise ValueError("Saved packet reference is stale. Search again for current evidence.")


def search_packets(
    terms: list[str], project_root: Path, *, retired: dict[str, WithdrawnSession] | None = None,
    subject: re.Pattern[str] | None = None,
    workspaces: dict[str, str] | None = None,
    turn_sources: dict[str, str] | None = None,
    workspace_turns: WorkspaceTurns | None = None,
    session_hints: dict[str, str] | None = None,
) -> list[RetrievalHit]:
    packet_dir = project_root / "data" / "exports" / "context_packets"
    if not packet_dir.exists():
        return []
    if retired is None:
        retired = withdrawn_sources(HarnessPaths(project_root=project_root))
    hits: list[RetrievalHit] = []
    legacy_sources = None
    for path in safe_project_artifacts(sorted(packet_dir.glob("*.json")), project_root, *_PACKET_PREFIX):
        packet = load_context_packet(path)
        if packet is None or (session_hints and (
            not packet.turn_summaries or packet.turn_summaries[0].session_id not in session_hints
        )):
            continue
        if workspace_turns is not None and not workspace_turns.accepts(packet):
            continue
        rel_path = path.relative_to(project_root).as_posix()
        # Never use an aggregate heading or whole-packet hit in an exact workspace search.
        include_aggregate = workspace_turns is None and packet_is_current(packet, retired)
        key = workspace_turns.scope.label_key if workspace_turns else packet.workspace_key
        if key is None and packet.turn_summaries and workspaces:
            # Old packets lack the derived key. Trust only the matching
            # finalized export, never a path supplied by the packet.
            session = packet.turn_summaries[0].session_id
            if legacy_sources is None:
                legacy_sources = {sid: raw for sid, raw, _, _ in finalized_exports(project_root)}
            header = _read_session_header(legacy_sources.get(session))
            if header.get("id") == session:
                key = workspace_key(header.get("cwd"))
        workspace = workspaces.get(key, "") if workspaces and key else ""
        if not workspace and session_hints and packet.turn_summaries:
            workspace = session_hints.get(packet.turn_summaries[0].session_id, "")
        if turn_sources is not None and packet.turn_summaries:
            turn_sources[rel_path] = packet.turn_summaries[0].session_id
        heading = subject.search(packet.task_title) if include_aggregate and subject else None
        previous = None
        target = ""
        for order, turn in enumerate(packet.turn_summaries, 1):
            if turn.session_id == packet.turn_summaries[0].session_id and turn_is_current(turn, retired, project_root):
                # A short follow-up can inherit the subject of the immediately
                # preceding turn, never the answer or values from that turn.
                hint = heading or previous
                hits.extend(summary_hit_if_match(
                    terms, rel_path, packet, turn, turn_order=order,
                    subject_hint=hint.group() if hint else "",
                    workspace_hint=workspace,
                    setting_target=target,
                ))
                previous = subject.search(f"{turn.request or ''}\n{turn.summary}") if subject else None
                target = selected_target(turn.request or "", re.sub(r"^\[\d+\] ", "", turn.summary))
            else:
                previous = None
                target = ""
        if not include_aggregate:
            continue
        # Preserve explicit ID lookups, but a generated thread name and
        # recovery boilerplate cannot identify the subject of an answer.
        packet_text = packet_search_text(packet, include_id=packet.packet_id.casefold() in terms)
        packet_score = score_text(packet_text, terms)
        if packet_score > 0:
            payload = packet_address(packet, rel_path)
            hits.append(
                RetrievalHit(
                    hit_id=encode_hit_id(payload),
                    source_type="packet",
                    source_path=rel_path,
                    title=packet.task_title,
                    snippet=make_snippet(packet_text, terms),
                    score=packet_score,
                    provenance=payload["provenance"],
                    search_text=packet_text,
                )
            )
        for unit in packet.unit_summaries:
            hits.extend(summary_hit_if_match(terms, rel_path, packet, unit))
        for micro in packet.micro_summaries:
            hits.extend(summary_hit_if_match(terms, rel_path, packet, micro))
    return hits


def summary_hit_if_match(
    terms: list[str],
    rel_path: str,
    packet: ContextPacket,
    summary: UnitSummary | MicroSummary,
    *,
    turn_order: int = 0,
    subject_hint: str = "",
    workspace_hint: str = "",
    setting_target: str = "",
) -> list[RetrievalHit]:
    if isinstance(summary, UnitSummary):
        content = "\n".join(
            [
                summary.title,
                summary.goal,
                *summary.decisions,
                *summary.progress,
                *summary.open_questions,
                *summary.related_pages,
            ]
        )
    else:
        content = "\n".join(
            [
                summary.summary,
                summary.why_it_matters,
                summary.request or "",
                summary.outcome or "",
                *summary.key_points,
                *summary.follow_up_questions,
                *summary.files,
                *summary.entities,
                *summary.concepts,
            ]
        )

    if turn_order:
        content = re.sub(r"(?m)^\[\d+\] ", "", summary.summary)
    score = score_text(content, terms)
    if turn_order and not score and (workspace_hint or subject_hint or score_text(_summary_title(summary), terms)):
        score = 0.5
    if score <= 0:
        return []
    payload = summary_address(packet, rel_path, summary)
    if turn_order:
        payload["turn_digest"] = turn_digest(summary)
    return [
        RetrievalHit(
            hit_id=encode_hit_id(payload),
            source_type=payload["source_type"],
            source_path=rel_path,
            title=payload["title"],
            snippet=make_snippet(content, terms),
            score=score,
            provenance=payload["provenance"],
            search_text=content,
            evidence_time=evidence_time(summary.provenance.ended_at) if summary.provenance else None,
            turn_order=turn_order,
            subject_hint=subject_hint,
            workspace_hint=workspace_hint,
            setting_target=setting_target,
        )
    ]


def packet_search_text(packet: ContextPacket, *, include_id: bool = True) -> str:
    pieces: list[str] = [packet.packet_id] if include_id else []
    if include_id or packet.task_title != packet.packet_id:
        pieces.append(packet.task_title)
    if packet.macro_context and not _AUTO_RECOVERY.fullmatch(packet.macro_context):
        pieces.append(packet.macro_context)
    pieces.extend(packet.critical_files)
    pieces.extend(packet.open_questions)
    for unit in packet.unit_summaries:
        pieces.extend([unit.title, unit.goal, *unit.decisions, *unit.progress, *unit.open_questions])
    for micro in packet.micro_summaries:
        pieces.extend(
            [
                micro.summary,
                micro.why_it_matters,
                micro.request or "",
                micro.outcome or "",
                *micro.key_points,
                *micro.follow_up_questions,
                *micro.files,
                *micro.concepts,
            ]
        )
    return "\n".join(piece for piece in pieces if piece)


def format_pointer(pointer: RawSessionReference | None) -> str:
    if pointer is None:
        return ""
    return pointer.source_ref()
