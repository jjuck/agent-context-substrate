from dataclasses import replace
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_context_substrate.atoms import (  # noqa: E402
    atom_content_key,
    source_kind_for,
    ClaimAtom,
    ConceptAtom,
    DecisionAtom,
    EntityAtom,
    QuestionAtom,
    extract_claim_atoms,
    extract_concept_atoms,
    extract_decision_atoms,
    extract_entity_atoms,
    extract_question_atoms,
)
from agent_context_substrate.models import EvidenceBackedText  # noqa: E402
from agent_context_substrate.summarizer import build_micro_summary_v2  # noqa: E402


def _raw_bundle() -> dict:
    return {
        "session": {"id": "session-atoms", "source": "telegram", "title": "Atoms"},
        "messages": [
            {"id": 1, "role": "user", "content": "Design claim atom extraction for README.md"},
            {"id": 2, "role": "assistant", "content": "Done.\n- Claims should cite message ids\n- Promotion candidates should use claims"},
        ],
    }


def test_extract_claim_atoms_from_micro_summary_v2() -> None:
    micro = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-atoms")

    atoms = extract_claim_atoms(packet_id="packet-atoms", micro_summaries=[micro])

    assert atoms == [
        ClaimAtom(
            atom_id="packet-atoms-claim-1",
            text="Claims should cite message ids",
            type="design_claim",
            subjects=[],
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            confidence=0.5,
            status="active",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            supports=[],
            contradicts=[],
            supersedes=[],
            content_key=atom_content_key("claim", "Claims should cite message ids"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1, 2],
        ),
        ClaimAtom(
            atom_id="packet-atoms-claim-2",
            text="Promotion candidates should use claims",
            type="design_claim",
            subjects=[],
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            confidence=0.5,
            status="active",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            supports=[],
            contradicts=[],
            supersedes=[],
            content_key=atom_content_key("claim", "Promotion candidates should use claims"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1, 2],
        ),
    ]
    assert ClaimAtom.from_dict(atoms[0].to_dict()) == atoms[0]


def test_extract_decision_entity_concept_and_question_atoms_from_micro_summary_v2() -> None:
    base = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-atoms")
    micro = replace(
        base,
        decisions=[EvidenceBackedText("Use packet-only by default", [1], 0.9)],
        entities=["Agent Context Substrate", "Hermes Agent", "Agent Context Substrate"],
        concepts=["packet-only", "summary lint", "packet-only"],
        open_questions=["Should stale claims be marked automatically?"],
    )

    decision_atoms = extract_decision_atoms(packet_id="packet-atoms", micro_summaries=[micro])
    entity_atoms = extract_entity_atoms(packet_id="packet-atoms", micro_summaries=[micro])
    concept_atoms = extract_concept_atoms(packet_id="packet-atoms", micro_summaries=[micro])
    question_atoms = extract_question_atoms(packet_id="packet-atoms", micro_summaries=[micro])

    assert decision_atoms == [
        DecisionAtom(
            atom_id="packet-atoms-decision-1",
            text="Use packet-only by default",
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            confidence=0.9,
            status="active",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            content_key=atom_content_key("decision", "Use packet-only by default"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1],
        )
    ]
    assert entity_atoms == [
        EntityAtom(
            atom_id="packet-atoms-entity-1",
            name="Agent Context Substrate",
            type="entity",
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            status="active",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            content_key=atom_content_key("entity", "Agent Context Substrate"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1, 2],
        ),
        EntityAtom(
            atom_id="packet-atoms-entity-2",
            name="Hermes Agent",
            type="entity",
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            status="active",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            content_key=atom_content_key("entity", "Hermes Agent"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1, 2],
        ),
    ]
    assert concept_atoms == [
        ConceptAtom(
            atom_id="packet-atoms-concept-1",
            name="packet-only",
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            status="active",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            content_key=atom_content_key("concept", "packet-only"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1, 2],
        ),
        ConceptAtom(
            atom_id="packet-atoms-concept-2",
            name="summary lint",
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            status="active",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            content_key=atom_content_key("concept", "summary lint"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1, 2],
        ),
    ]
    assert question_atoms == [
        QuestionAtom(
            atom_id="packet-atoms-question-1",
            text="Should stale claims be marked automatically?",
            source_refs=["packet:packet-atoms#micro-atoms", "hermes-session:session-atoms#messages=1,2"],
            status="open",
            first_seen=micro.metadata.created_at,
            last_seen=micro.metadata.created_at,
            content_key=atom_content_key("question", "Should stale claims be marked automatically?"),
            packet_id="packet-atoms",
            session_id="session-atoms",
            evidence_message_ids=[1, 2],
        )
    ]
    assert DecisionAtom.from_dict(decision_atoms[0].to_dict()) == decision_atoms[0]
    assert EntityAtom.from_dict(entity_atoms[0].to_dict()) == entity_atoms[0]
    assert ConceptAtom.from_dict(concept_atoms[0].to_dict()) == concept_atoms[0]
    assert QuestionAtom.from_dict(question_atoms[0].to_dict()) == question_atoms[0]


def test_content_key_is_stable_across_packets_and_normalizes_surface_noise() -> None:
    first = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-a")
    other_bundle = _raw_bundle()
    other_bundle["session"]["id"] = "session-other"
    second = build_micro_summary_v2(raw_bundle=other_bundle, micro_id="micro-b")

    left = extract_claim_atoms(packet_id="packet-a", micro_summaries=[first])
    right = extract_claim_atoms(packet_id="packet-b", micro_summaries=[second])

    assert [atom.content_key for atom in left] == [atom.content_key for atom in right]
    assert left[0].atom_id != right[0].atom_id
    assert atom_content_key("claim", "  Use  SQLite.") == atom_content_key("claim", "use sqlite")
    assert atom_content_key("claim", "use sqlite") != atom_content_key("decision", "use sqlite")
    assert atom_content_key("claim", "use sqlite") != atom_content_key("claim", "use postgres")


def test_source_kind_prefers_user_then_tool_then_assistant() -> None:
    roles = {1: "user", 2: "assistant", 3: "tool"}

    assert source_kind_for([1, 2], roles) == "user"
    assert source_kind_for([2, 3], roles) == "tool"
    assert source_kind_for([2], roles) == "assistant"
    assert source_kind_for([9], roles) == "unknown"
    assert source_kind_for([1], None) == "unknown"


def test_decision_source_kind_uses_item_level_evidence() -> None:
    base = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-atoms")
    micro = replace(
        base,
        decisions=[
            EvidenceBackedText("User chose SQLite", [1], 0.9),
            EvidenceBackedText("Assistant suggested caching", [2], 0.6),
        ],
    )
    roles = {"session-atoms": {1: "user", 2: "assistant"}}

    atoms = extract_decision_atoms(packet_id="packet-atoms", micro_summaries=[micro], message_roles=roles)

    assert [(atom.evidence_message_ids, atom.source_kind) for atom in atoms] == [([1], "user"), ([2], "assistant")]


def test_legacy_atom_payloads_without_identity_fields_still_load() -> None:
    legacy_claim = {
        "atom_id": "p-claim-1", "text": "t", "type": "design_claim", "subjects": [], "source_refs": [],
        "confidence": 0.5, "status": "active", "first_seen": "", "last_seen": "",
        "supports": [], "contradicts": [], "supersedes": [],
    }
    legacy_decision = {
        "atom_id": "p-decision-1", "text": "t", "source_refs": [], "confidence": 0.5,
        "status": "active", "first_seen": "", "last_seen": "",
    }

    claim = ClaimAtom.from_dict(legacy_claim)
    decision = DecisionAtom.from_dict(legacy_decision)

    assert (claim.content_key, claim.source_kind, claim.evidence_message_ids) == ("", "unknown", [])
    assert (decision.supersedes, decision.superseded_by, decision.contradicts) == ([], [], [])
    assert DecisionAtom.from_dict(decision.to_dict()) == decision
