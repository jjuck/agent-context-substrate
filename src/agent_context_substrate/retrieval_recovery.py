from __future__ import annotations

from pathlib import Path

from .models import ContextPacket
from .paths import HarnessPaths
from .retrieval_ids import encode_hit_id
from .retrieval_packets import packet_address, packet_is_current
from .retrieval_scoring import make_snippet, score_text
from .retrieval_sources import load_context_packet, load_json_object
from .retrieval_types import RetrievalHit
from .safe_paths import is_safe_project_artifact_path
from .withdrawals import WithdrawnSession, withdrawn_sources


_RECOVERY_BRIEF_PREFIX = ("data", "exports", "recovery")
_RECOVERY_PACKET_PREFIX = ("data", "exports", "context_packets")


def brief_address(brief: dict, source_path: str, episode: dict | None = None) -> dict:
    """Use the same source fields for discovery and for opening a saved result."""
    session_id = str(brief.get("session_id") or Path(source_path).stem)
    address = {"source_type": "recovery_brief", "source_path": source_path, "session_id": session_id}
    if episode is not None:
        return {
            **address,
            "episode_id": episode["id"],
            "input_hash": episode["input_hash"],
            "title": f"{brief['task_title']} · {episode['start']}–{episode['end']}",
            "provenance": [f"episode:{episode['id']}", episode["pointer"]],
        }
    return {
        **address,
        "packet_id": str(brief.get("packet_id", "")),
        "title": str(brief.get("task_title") or session_id),
        "provenance": [f"recovery:{session_id}", *(str(item) for item in brief.get("provenance", []) if item)],
    }


def replaced_by_episodes(project_root: Path, packet_path: Path) -> bool:
    """An old packet may contain decisions omitted from the newer episode brief."""
    updated = project_root / "data/exports/recovery" / packet_path.name
    return (
        is_safe_project_artifact_path(updated, project_root, *_RECOVERY_BRIEF_PREFIX)
        and updated.is_file()
        and bool((load_json_object(updated) or {}).get("episode_recovery"))
    )


def search_recovery_briefs(
    terms: list[str], project_root: Path, *, retired: dict[str, WithdrawnSession] | None = None,
    include_history: bool = False,
) -> list[RetrievalHit]:
    recovery_dir = project_root / "data" / "exports" / "recovery"
    if not recovery_dir.exists():
        return []
    if retired is None:
        retired = withdrawn_sources(HarnessPaths(project_root=project_root))
    hits: list[RetrievalHit] = []
    for path in sorted(recovery_dir.glob("*.json")):
        if not is_safe_project_artifact_path(path, project_root, *_RECOVERY_BRIEF_PREFIX):
            continue
        payload = load_json_object(path)
        if payload is None:
            continue
        if not include_history and (payload.get("episode_recovery") or payload.get("session_id", path.stem) in retired):
            from .episode_recovery import outdated

            if outdated(project_root, {"session_id": path.stem, **payload}, retired=retired):
                continue
        if payload.get("episode_recovery"):
            for episode in payload["episode_recovery"].get("episodes", []):
                if episode["superseded"] or episode.get("withdrawn"):
                    continue
                excerpt = " ".join(i["text"] for i in episode["summary"]["items"])
                relevance = score_text(excerpt, terms)
                if relevance <= 0:
                    continue
                rel = path.relative_to(project_root).as_posix()
                address = brief_address(payload, rel, episode)
                hits.append(
                    RetrievalHit(
                        encode_hit_id(address),
                        "recovery_brief",
                        rel,
                        address["title"],
                        make_snippet(excerpt, terms),
                        relevance,
                        address["provenance"],
                    )
                )
        content = recovery_brief_search_text(payload)
        score = score_text(content, terms)
        if score <= 0:
            continue
        rel_path = path.relative_to(project_root).as_posix()
        hit_payload = brief_address(payload, rel_path)
        hits.append(
            RetrievalHit(
                hit_id=encode_hit_id(hit_payload),
                source_type="recovery_brief",
                source_path=rel_path,
                title=hit_payload["title"],
                snippet=make_snippet(content, terms),
                score=score,
                provenance=hit_payload["provenance"],
            )
        )
    return hits


def search_recovery_packets(
    terms: list[str], project_root: Path, *, retired: dict[str, WithdrawnSession] | None = None,
) -> list[RetrievalHit]:
    packet_dir = project_root / "data" / "exports" / "context_packets"
    if not packet_dir.exists():
        return []
    if retired is None:
        retired = withdrawn_sources(HarnessPaths(project_root=project_root))
    hits: list[RetrievalHit] = []
    for path in sorted(packet_dir.glob("*.json")):
        if not is_safe_project_artifact_path(path, project_root, *_RECOVERY_PACKET_PREFIX):
            continue
        packet = load_context_packet(path)
        if packet is None or not packet_is_current(packet, retired):
            continue
        if replaced_by_episodes(project_root, path):
            continue
        content = packet_recovery_search_text(packet)
        score = score_text(content, terms)
        if score <= 0:
            continue
        rel_path = path.relative_to(project_root).as_posix()
        hit_payload = packet_address(packet, rel_path, recovery=True)
        hits.append(
            RetrievalHit(
                hit_id=encode_hit_id(hit_payload),
                source_type="recovery_packet",
                source_path=rel_path,
                title=packet.task_title,
                snippet=make_snippet(content, terms),
                score=score,
                provenance=hit_payload["provenance"],
            )
        )
    return hits


def recovery_brief_search_text(payload: dict[str, object]) -> str:
    pieces: list[str] = []
    for key in (
        "session_id",
        "packet_id",
        "task_title",
        "macro_context",
        "decisions",
        "progress",
        "next_actions",
        "risk_notes",
        "critical_files",
        "open_questions",
        "related_pages",
        "provenance",
    ):
        pieces.extend(_flatten_text_value(payload.get(key)))
    return "\n".join(piece for piece in pieces if piece)


def packet_recovery_search_text(packet: ContextPacket) -> str:
    pieces: list[str] = [packet.packet_id, packet.task_title, packet.macro_context]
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


def _flatten_text_value(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, list):
        pieces: list[str] = []
        for item in value:
            pieces.extend(_flatten_text_value(item))
        return pieces
    if isinstance(value, dict):
        pieces: list[str] = []
        for item in value.values():
            pieces.extend(_flatten_text_value(item))
        return pieces
    return [str(value)]
