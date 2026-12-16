from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json

from agent_context_substrate.artifact_pipeline import (
    export_promotion_candidates,
    export_revision_promotion_candidates,
    lint_promotions,
)
from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.atoms import ClaimAtom, atom_content_key
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.topic_map import build_topic_map, export_topic_map

OLD = "Use JSON for the topic map storage"
NEW = "Use SQLite for the topic map storage"
T1 = "2026-12-02T09:00:00+00:00"


def _setup(tmp_path: Path) -> HarnessPaths:
    paths = HarnessPaths(project_root=tmp_path / "project", home_dir=tmp_path / "home")
    atom_dir = paths.project_root / "data" / "atoms"
    atom_dir.mkdir(parents=True)
    claims = [
        ClaimAtom(
            atom_id=f"p1-claim-{index}",
            text=text,
            type="design_claim",
            subjects=[],
            source_refs=["packet:p1#micro-1", "codex-thread:t1#messages=1"],
            confidence=0.7,
            status="active",
            first_seen="",
            last_seen="",
            supports=[],
            contradicts=[],
            supersedes=[],
            content_key=atom_content_key("claim", text),
        )
        for index, text in enumerate([OLD, "Keep evidence ids on every claim"], start=1)
    ]
    (atom_dir / "claims.jsonl").write_text(
        "".join(json.dumps(claim.to_dict()) + "\n" for claim in claims), encoding="utf-8"
    )
    return paths


def _approve_revision(paths: HarnessPaths, *, now: datetime | None = None) -> str:
    event, _ = propose_atom_revision(
        paths=paths,
        kind="revise",
        target="p1-claim-1",
        new_text=NEW,
        evidence_refs=["codex-thread:t1#messages=7"],
        event_time=T1,
        reason="user corrected the storage choice",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=now)
    return event.event_id


def _search(paths: HarnessPaths, **kwargs) -> list[str]:
    export_topic_map(
        topic_map=build_topic_map(project_root=paths.project_root, wiki_root=paths.project_root / "wiki"),
        project_root=paths.project_root,
    )
    hits = search_knowledge(
        "topic map storage", project_root=paths.project_root, wiki_root=paths.project_root / "wiki", limit=50, **kwargs
    )
    return [provenance for hit in hits for provenance in hit.provenance]


def test_superseded_claims_leave_default_search_but_stay_in_history(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    assert "topic-map-node:claim:p1-claim-1" in _search(paths)

    reviewed_at = datetime(2026, 12, 5, tzinfo=timezone.utc)
    _approve_revision(paths, now=reviewed_at)

    assert "topic-map-node:claim:p1-claim-1" not in _search(paths)
    assert "topic-map-node:claim:p1-claim-1" in _search(paths, include_history=True)
    before_review = (reviewed_at - timedelta(days=1)).isoformat()
    assert "topic-map-node:claim:p1-claim-1" in _search(paths, as_of=before_review)
    assert "topic-map-node:claim:p1-claim-1" not in _search(paths, mode="graph")


def test_new_promotions_skip_superseded_claims(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    _approve_revision(paths)

    json_path, _ = export_promotion_candidates(packet_id="p1", paths=paths)

    evidence = [item for candidate in json.loads(json_path.read_text(encoding="utf-8")) for item in candidate["evidence"]]
    assert "claim:p1-claim-1" not in evidence
    assert "claim:p1-claim-2" in evidence


def test_revising_a_promoted_claim_creates_a_review_candidate_not_a_wiki_write(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    promotions_dir = paths.project_root / "data" / "promotions"
    promotions_dir.mkdir(parents=True)
    (promotions_dir / "p1.json").write_text(
        json.dumps([{
            "candidate_id": "p1-candidate-1", "packet_id": "p1", "kind": "wiki_update",
            "target_page": "20 지식/topic-map.md", "reason": "r", "evidence": ["claim:p1-claim-1"],
            "proposed_change": OLD, "proposed_action": "update_existing", "confidence": 0.7, "status": "applied",
        }]),
        encoding="utf-8",
    )
    assert export_revision_promotion_candidates(paths=paths) is None  # nothing revised yet

    event_id = _approve_revision(paths)
    path = export_revision_promotion_candidates(paths=paths)

    candidates = json.loads(path.read_text(encoding="utf-8"))
    assert [candidate["candidate_id"] for candidate in candidates] == [
        f"atom-revisions-p1-candidate-1-{atom_content_key('claim', NEW)}"
    ]
    assert candidates[0]["target_page"] == "20 지식/topic-map.md"
    assert candidates[0]["proposed_change"] == NEW
    assert candidates[0]["status"] == "pending"
    assert f"revision:{event_id}" in candidates[0]["evidence"]
    assert not (paths.project_root / "wiki").exists()

    # Review status survives regeneration.
    candidates[0]["status"] = "accepted"
    path.write_text(json.dumps(candidates), encoding="utf-8")
    regenerated = json.loads(export_revision_promotion_candidates(paths=paths).read_text(encoding="utf-8"))
    assert regenerated[0]["status"] == "accepted"


def test_lint_reports_unapplied_weak_and_waiting_revisions(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    (paths.project_root / "data" / "atoms" / "decisions.jsonl").write_text(
        json.dumps({"atom_id": "p1-decision-1", "text": "Ship Friday"}) + "\n", encoding="utf-8"
    )
    first = _approve_revision(paths)
    conflicting, _ = propose_atom_revision(
        paths=paths, kind="retract", target=atom_content_key("claim", OLD), evidence_refs=["x"],
        event_time=T1, reason="late", base_revision=0,
    )
    review_atom_revision(paths=paths, event_id=conflicting.event_id, decision="approved")
    weak, _ = propose_atom_revision(
        paths=paths, kind="revise", target="p1-decision-1", new_text="Ship Monday", evidence_refs=["x"],
        event_time=T1, reason="guess",
    )
    review_atom_revision(paths=paths, event_id=weak.event_id, decision="approved", allow_weak_evidence=True)
    old = datetime.now(timezone.utc) - timedelta(days=30)
    propose_atom_revision(
        paths=paths, kind="retract", target="p1-claim-2", evidence_refs=["x"], event_time=T1, reason="stale?",
        now=old,
    )

    codes = {(issue.code, issue.ref) for issue in lint_promotions(paths).issues}

    assert ("atom_revision_conflict", f"revision:{conflicting.event_id}") in codes
    assert ("atom_revision_weak_decision", f"revision:{weak.event_id}") in codes
    assert any(code == "atom_revision_backlog" for code, _ in codes)
    assert not any(ref == f"revision:{first}" for _, ref in codes)


def test_successive_revisions_of_a_promoted_claim_propose_the_current_statement(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    promotions_dir = paths.project_root / "data" / "promotions"
    promotions_dir.mkdir(parents=True)
    (promotions_dir / "p1.json").write_text(json.dumps([{
        "candidate_id": "p1-candidate-1", "packet_id": "p1", "kind": "wiki_update", "target_page": "20 지식/map.md",
        "reason": "r", "evidence": ["claim:p1-claim-1"], "proposed_change": OLD, "proposed_action": "update_existing",
        "confidence": 0.7, "status": "applied",
    }]), encoding="utf-8")
    first = _approve_revision(paths)
    export_revision_promotion_candidates(paths=paths)

    newest = "Use DuckDB for the topic map storage"
    second, _ = propose_atom_revision(
        paths=paths, kind="revise", target=atom_content_key("claim", NEW), new_text=newest,
        evidence_refs=["codex-thread:t1#messages=9"], event_time="2026-12-03T09:00:00+00:00", reason="again",
    )
    review_atom_revision(paths=paths, event_id=second.event_id, decision="approved")
    candidates = {
        c["candidate_id"]: c
        for c in json.loads(export_revision_promotion_candidates(paths=paths).read_text(encoding="utf-8"))
    }

    current = candidates[f"atom-revisions-p1-candidate-1-{atom_content_key('claim', newest)}"]
    assert current["proposed_change"] == newest and current["status"] == "pending"
    assert current["evidence"][:2] == [f"revision:{first}", f"revision:{second.event_id}"]
    obsolete = candidates[f"atom-revisions-p1-candidate-1-{atom_content_key('claim', NEW)}"]
    assert obsolete["status"] == "superseded"


def test_graph_paths_through_superseded_claims_are_hidden(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    _approve_revision(paths)
    export_topic_map(
        topic_map=build_topic_map(project_root=paths.project_root, wiki_root=paths.project_root / "wiki"),
        project_root=paths.project_root,
    )

    def paths_found(**kwargs) -> list[str]:
        hits = search_knowledge("topic map storage", project_root=paths.project_root,
                                wiki_root=paths.project_root / "wiki", mode="graph", graph_depth=1, limit=200, **kwargs)
        return [p for hit in hits for p in hit.provenance if p.startswith("topic-map-path:") and "p1-claim-1" in p]

    assert paths_found() == []
    assert paths_found(include_history=True)

