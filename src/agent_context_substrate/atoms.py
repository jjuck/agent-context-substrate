from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
import hashlib
import unicodedata

from .models import EvidenceBackedText, MicroSummaryV2

SOURCE_KIND_USER = "user"
SOURCE_KIND_TOOL = "tool"
SOURCE_KIND_ASSISTANT = "assistant"
SOURCE_KIND_UNKNOWN = "unknown"
SOURCE_KINDS = (SOURCE_KIND_USER, SOURCE_KIND_TOOL, SOURCE_KIND_ASSISTANT, SOURCE_KIND_UNKNOWN)

# session_id -> {message_id: role}; used to tell user-, tool- and assistant-backed atoms apart.
MessageRoles = Mapping[str, Mapping[int, str]]


def normalize_atom_text(value: str) -> str:
    """Normalize text for identity: NFKC, casefold, collapsed whitespace, no trailing punctuation."""

    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = " ".join(normalized.split())
    return normalized.rstrip(" .,;:!?。")


def atom_content_key(kind: str, text: str) -> str:
    """Stable identity for an atom's meaning within one project store.

    Exact match after normalization only: rephrasings get different keys and are
    handled as revision candidates, never merged by similarity.
    """

    digest = hashlib.sha256(f"{kind}\x1f{normalize_atom_text(text)}".encode("utf-8")).hexdigest()
    return f"{kind}:{digest[:24]}"


def source_kind_for(evidence_message_ids: list[int], roles: Mapping[int, str] | None) -> str:
    """Strongest provenance among the evidence messages: user > tool > assistant."""

    if not roles or not evidence_message_ids:
        return SOURCE_KIND_UNKNOWN
    found = {roles.get(message_id, "") for message_id in evidence_message_ids}
    for kind in (SOURCE_KIND_USER, SOURCE_KIND_TOOL, SOURCE_KIND_ASSISTANT):
        if kind in found:
            return kind
    return SOURCE_KIND_UNKNOWN


def _identity_dict(atom: Any) -> dict[str, Any]:
    return {
        "content_key": atom.content_key,
        "packet_id": atom.packet_id,
        "session_id": atom.session_id,
        "evidence_message_ids": list(atom.evidence_message_ids),
        "source_kind": atom.source_kind,
    }


def _identity_kwargs(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "content_key": str(payload.get("content_key") or ""),
        "packet_id": str(payload.get("packet_id") or ""),
        "session_id": str(payload.get("session_id") or ""),
        "evidence_message_ids": [int(value) for value in payload.get("evidence_message_ids", [])],
        "source_kind": str(payload.get("source_kind") or SOURCE_KIND_UNKNOWN),
    }


@dataclass(frozen=True)
class ClaimAtom:
    atom_id: str
    text: str
    type: str
    subjects: list[str]
    source_refs: list[str]
    confidence: float
    status: str
    first_seen: str
    last_seen: str
    supports: list[str]
    contradicts: list[str]
    supersedes: list[str]
    content_key: str = ""
    packet_id: str = ""
    session_id: str = ""
    evidence_message_ids: list[int] = field(default_factory=list)
    source_kind: str = SOURCE_KIND_UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "text": self.text,
            "type": self.type,
            "subjects": list(self.subjects),
            "source_refs": list(self.source_refs),
            "confidence": self.confidence,
            "status": self.status,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "supports": list(self.supports),
            "contradicts": list(self.contradicts),
            "supersedes": list(self.supersedes),
            **_identity_dict(self),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ClaimAtom":
        return cls(
            atom_id=str(payload["atom_id"]),
            text=str(payload["text"]),
            type=str(payload["type"]),
            subjects=list(payload.get("subjects", [])),
            source_refs=list(payload.get("source_refs", [])),
            confidence=float(payload["confidence"]),
            status=str(payload["status"]),
            first_seen=str(payload["first_seen"]),
            last_seen=str(payload["last_seen"]),
            supports=list(payload.get("supports", [])),
            contradicts=list(payload.get("contradicts", [])),
            supersedes=list(payload.get("supersedes", [])),
            **_identity_kwargs(payload),
        )


@dataclass(frozen=True)
class DecisionAtom:
    atom_id: str
    text: str
    source_refs: list[str]
    confidence: float
    status: str
    first_seen: str
    last_seen: str
    supersedes: list[str] = field(default_factory=list)
    superseded_by: list[str] = field(default_factory=list)
    contradicts: list[str] = field(default_factory=list)
    content_key: str = ""
    packet_id: str = ""
    session_id: str = ""
    evidence_message_ids: list[int] = field(default_factory=list)
    source_kind: str = SOURCE_KIND_UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "text": self.text,
            "source_refs": list(self.source_refs),
            "confidence": self.confidence,
            "status": self.status,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "supersedes": list(self.supersedes),
            "superseded_by": list(self.superseded_by),
            "contradicts": list(self.contradicts),
            **_identity_dict(self),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DecisionAtom":
        return cls(
            atom_id=str(payload["atom_id"]),
            text=str(payload["text"]),
            source_refs=list(payload.get("source_refs", [])),
            confidence=float(payload["confidence"]),
            status=str(payload["status"]),
            first_seen=str(payload["first_seen"]),
            last_seen=str(payload["last_seen"]),
            supersedes=list(payload.get("supersedes", [])),
            superseded_by=list(payload.get("superseded_by", [])),
            contradicts=list(payload.get("contradicts", [])),
            **_identity_kwargs(payload),
        )


@dataclass(frozen=True)
class EntityAtom:
    atom_id: str
    name: str
    type: str
    source_refs: list[str]
    status: str
    first_seen: str
    last_seen: str
    content_key: str = ""
    packet_id: str = ""
    session_id: str = ""
    evidence_message_ids: list[int] = field(default_factory=list)
    source_kind: str = SOURCE_KIND_UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "name": self.name,
            "type": self.type,
            "source_refs": list(self.source_refs),
            "status": self.status,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            **_identity_dict(self),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "EntityAtom":
        return cls(
            atom_id=str(payload["atom_id"]),
            name=str(payload["name"]),
            type=str(payload["type"]),
            source_refs=list(payload.get("source_refs", [])),
            status=str(payload["status"]),
            first_seen=str(payload["first_seen"]),
            last_seen=str(payload["last_seen"]),
            **_identity_kwargs(payload),
        )


@dataclass(frozen=True)
class ConceptAtom:
    atom_id: str
    name: str
    source_refs: list[str]
    status: str
    first_seen: str
    last_seen: str
    content_key: str = ""
    packet_id: str = ""
    session_id: str = ""
    evidence_message_ids: list[int] = field(default_factory=list)
    source_kind: str = SOURCE_KIND_UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "name": self.name,
            "source_refs": list(self.source_refs),
            "status": self.status,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            **_identity_dict(self),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ConceptAtom":
        return cls(
            atom_id=str(payload["atom_id"]),
            name=str(payload["name"]),
            source_refs=list(payload.get("source_refs", [])),
            status=str(payload["status"]),
            first_seen=str(payload["first_seen"]),
            last_seen=str(payload["last_seen"]),
            **_identity_kwargs(payload),
        )


@dataclass(frozen=True)
class QuestionAtom:
    atom_id: str
    text: str
    source_refs: list[str]
    status: str
    first_seen: str
    last_seen: str
    content_key: str = ""
    packet_id: str = ""
    session_id: str = ""
    evidence_message_ids: list[int] = field(default_factory=list)
    source_kind: str = SOURCE_KIND_UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "text": self.text,
            "source_refs": list(self.source_refs),
            "status": self.status,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            **_identity_dict(self),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "QuestionAtom":
        return cls(
            atom_id=str(payload["atom_id"]),
            text=str(payload["text"]),
            source_refs=list(payload.get("source_refs", [])),
            status=str(payload["status"]),
            first_seen=str(payload["first_seen"]),
            last_seen=str(payload["last_seen"]),
            **_identity_kwargs(payload),
        )


def _identity(
    *,
    kind: str,
    text: str,
    packet_id: str,
    micro: MicroSummaryV2,
    evidence_message_ids: list[int],
    message_roles: MessageRoles | None,
) -> dict[str, Any]:
    roles = message_roles.get(micro.session_id) if message_roles else None
    return {
        "content_key": atom_content_key(kind, text),
        "packet_id": packet_id,
        "session_id": micro.session_id,
        "evidence_message_ids": list(evidence_message_ids),
        "source_kind": source_kind_for(evidence_message_ids, roles),
    }


def extract_claim_atoms(
    *,
    packet_id: str,
    micro_summaries: list[MicroSummaryV2],
    message_roles: MessageRoles | None = None,
) -> list[ClaimAtom]:
    atoms: list[ClaimAtom] = []
    for micro in micro_summaries:
        claims = _claims_or_fallback(micro)
        for claim in claims:
            index = len(atoms) + 1
            created_at = _created_at(micro)
            atoms.append(
                ClaimAtom(
                    atom_id=f"{packet_id}-claim-{index}",
                    text=claim.text,
                    type="design_claim",
                    subjects=[*micro.entities, *micro.concepts],
                    source_refs=_source_refs(packet_id=packet_id, micro=micro),
                    confidence=claim.confidence,
                    status="active",
                    first_seen=created_at,
                    last_seen=created_at,
                    supports=[],
                    contradicts=[],
                    supersedes=[],
                    **_identity(
                        kind="claim",
                        text=claim.text,
                        packet_id=packet_id,
                        micro=micro,
                        evidence_message_ids=_evidence_ids(claim, micro),
                        message_roles=message_roles,
                    ),
                )
            )
    return atoms


def extract_decision_atoms(
    *,
    packet_id: str,
    micro_summaries: list[MicroSummaryV2],
    message_roles: MessageRoles | None = None,
) -> list[DecisionAtom]:
    atoms: list[DecisionAtom] = []
    for micro in micro_summaries:
        for decision in micro.decisions:
            created_at = _created_at(micro)
            atoms.append(
                DecisionAtom(
                    atom_id=f"{packet_id}-decision-{len(atoms) + 1}",
                    text=decision.text,
                    source_refs=_source_refs(packet_id=packet_id, micro=micro),
                    confidence=decision.confidence,
                    status="active",
                    first_seen=created_at,
                    last_seen=created_at,
                    **_identity(
                        kind="decision",
                        text=decision.text,
                        packet_id=packet_id,
                        micro=micro,
                        evidence_message_ids=_evidence_ids(decision, micro),
                        message_roles=message_roles,
                    ),
                )
            )
    return atoms


def extract_entity_atoms(
    *,
    packet_id: str,
    micro_summaries: list[MicroSummaryV2],
    message_roles: MessageRoles | None = None,
) -> list[EntityAtom]:
    atoms: list[EntityAtom] = []
    seen: set[str] = set()
    for micro in micro_summaries:
        for entity in micro.entities:
            normalized = _normalize_name(entity)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            created_at = _created_at(micro)
            atoms.append(
                EntityAtom(
                    atom_id=f"{packet_id}-entity-{len(atoms) + 1}",
                    name=entity,
                    type="entity",
                    source_refs=_source_refs(packet_id=packet_id, micro=micro),
                    status="active",
                    first_seen=created_at,
                    last_seen=created_at,
                    **_identity(
                        kind="entity",
                        text=entity,
                        packet_id=packet_id,
                        micro=micro,
                        evidence_message_ids=list(micro.message_ids),
                        message_roles=message_roles,
                    ),
                )
            )
    return atoms


def extract_concept_atoms(
    *,
    packet_id: str,
    micro_summaries: list[MicroSummaryV2],
    message_roles: MessageRoles | None = None,
) -> list[ConceptAtom]:
    atoms: list[ConceptAtom] = []
    seen: set[str] = set()
    for micro in micro_summaries:
        for concept in micro.concepts:
            normalized = _normalize_name(concept)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            created_at = _created_at(micro)
            atoms.append(
                ConceptAtom(
                    atom_id=f"{packet_id}-concept-{len(atoms) + 1}",
                    name=concept,
                    source_refs=_source_refs(packet_id=packet_id, micro=micro),
                    status="active",
                    first_seen=created_at,
                    last_seen=created_at,
                    **_identity(
                        kind="concept",
                        text=concept,
                        packet_id=packet_id,
                        micro=micro,
                        evidence_message_ids=list(micro.message_ids),
                        message_roles=message_roles,
                    ),
                )
            )
    return atoms


def extract_question_atoms(
    *,
    packet_id: str,
    micro_summaries: list[MicroSummaryV2],
    message_roles: MessageRoles | None = None,
) -> list[QuestionAtom]:
    atoms: list[QuestionAtom] = []
    seen: set[str] = set()
    for micro in micro_summaries:
        for question in micro.open_questions:
            normalized = _normalize_name(question)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            created_at = _created_at(micro)
            atoms.append(
                QuestionAtom(
                    atom_id=f"{packet_id}-question-{len(atoms) + 1}",
                    text=question,
                    source_refs=_source_refs(packet_id=packet_id, micro=micro),
                    status="open",
                    first_seen=created_at,
                    last_seen=created_at,
                    **_identity(
                        kind="question",
                        text=question,
                        packet_id=packet_id,
                        micro=micro,
                        evidence_message_ids=list(micro.message_ids),
                        message_roles=message_roles,
                    ),
                )
            )
    return atoms


def _claims_or_fallback(micro: MicroSummaryV2) -> list[EvidenceBackedText]:
    if micro.claims:
        return list(micro.claims)
    if not micro.knowledge_summary.strip():
        return []
    return [
        EvidenceBackedText(
            text=micro.knowledge_summary,
            evidence_message_ids=list(micro.message_ids),
            confidence=0.4,
        )
    ]


def _evidence_ids(item: EvidenceBackedText, micro: MicroSummaryV2) -> list[int]:
    """Item-level evidence when the summary cites it; otherwise the whole micro slice."""

    return list(item.evidence_message_ids) or list(micro.message_ids)


def _source_refs(*, packet_id: str, micro: MicroSummaryV2) -> list[str]:
    return [f"packet:{packet_id}#{micro.micro_id}", _format_raw_source_ref(micro)]


def _created_at(micro: MicroSummaryV2) -> str:
    return micro.metadata.created_at if micro.metadata else ""


def _normalize_name(value: str) -> str:
    return " ".join(value.strip().casefold().split())


def _format_raw_source_ref(micro: MicroSummaryV2) -> str:
    if micro.provenance:
        return micro.provenance.source_ref()
    message_ids = ",".join(str(message_id) for message_id in micro.message_ids)
    return f"hermes-session:{micro.session_id}#messages={message_ids}"
