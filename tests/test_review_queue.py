from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.promotions import PromotionCandidate
from agent_context_substrate.review_queue import (
    load_queue,
    plan_duplicates,
    reconcile_new_candidates,
    summarize_queue,
)


NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def _candidate_dict(packet_id: str, index: int, text: str, *, target: str = "Hermes", status: str = "pending", age_days: float = 1.0, confidence: float = 0.9) -> dict[str, object]:
    return {
        "candidate_id": f"{packet_id}-candidate-{index}",
        "packet_id": packet_id,
        "kind": "wiki_update",
        "target_page": target,
        "reason": "Claim may update durable wiki knowledge.",
        "evidence": [f"claim:{packet_id}-claim-{index}"],
        "proposed_change": text,
        "proposed_action": "update_existing",
        "confidence": confidence,
        "status": status,
        "created_at": (NOW - timedelta(days=age_days)).isoformat(),
    }


def _write_packet(project_root: Path, packet_id: str, items: list[dict[str, object]]) -> Path:
    path = project_root / "data" / "promotions" / f"{packet_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "acs"
    _write_packet(
        root,
        "packet-a",
        [
            _candidate_dict("packet-a", 1, "Hermes keeps the wiki in sync.", age_days=40),
            _candidate_dict("packet-a", 2, "Old note nobody reviewed.", target="Codex", age_days=45, confidence=0.4),
        ],
    )
    _write_packet(
        root,
        "packet-b",
        [
            _candidate_dict("packet-b", 1, "hermes keeps the wiki in sync", age_days=3),
            _candidate_dict("packet-b", 2, "Applied fact.", target="GitHub", status="applied", age_days=10),
        ],
    )
    _write_packet(root, "packet-c", [_candidate_dict("packet-c", 1, "Applied fact!", target="github", age_days=2)])
    return root


def test_summarize_queue_groups_pending_and_counts_duplicates(project: Path) -> None:
    items = load_queue(HarnessPaths(project_root=project))

    summary = summarize_queue(items, now=NOW)

    assert summary["total"] == 5
    assert summary["statuses"] == {"pending": 4, "applied": 1}
    assert summary["pending_duplicates"] == 2
    assert summary["pending_age_days"]["over_30"] == 2
    groups = {row["group"]: row for row in summary["groups"]}
    assert groups["Hermes"]["pending"] == 2 and groups["Hermes"]["duplicates"] == 1
    assert groups["Hermes"]["oldest_age_days"] == 40.0


def test_plan_duplicates_keeps_applied_claim_then_oldest_pending(project: Path) -> None:
    plan = plan_duplicates(load_queue(HarnessPaths(project_root=project)))

    assert plan.changes == {
        "packet-b-candidate-1": ("duplicate", {"duplicate_of": "packet-a-candidate-1"}),
        "packet-c-candidate-1": ("duplicate", {"duplicate_of": "packet-b-candidate-2"}),
    }


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, object]]:
    code = main(["review-queue", *args, "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_review_queue_cli_previews_then_writes(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = ["--project-root", str(project)]

    assert main(["review-queue", "reject", *root]) == 2
    capsys.readouterr()

    code, preview = _run(capsys, "reject", *root, "--target-page", "codex")
    assert code == 0 and preview["matched"] == 1 and preview["dry_run"] is True
    assert json.loads((project / "data/promotions/packet-a.json").read_text(encoding="utf-8"))[1]["status"] == "pending"

    code, result = _run(capsys, "reject", *root, "--target-page", "codex", "--yes", "--reviewer", "me", "--note", "stale")
    assert result["written"] == {"rejected": 1}
    item = json.loads((project / "data/promotions/packet-a.json").read_text(encoding="utf-8"))[1]
    assert item["status"] == "rejected" and item["reviewer"] == "me" and item["review_note"] == "stale"
    assert "Status: `rejected`" in (project / "data/promotions/packet-a.md").read_text(encoding="utf-8")

    code, result = _run(capsys, "dedupe", *root, "--yes")
    assert result["written"] == {"duplicate": 2}
    item = json.loads((project / "data/promotions/packet-c.json").read_text(encoding="utf-8"))[0]
    assert item["status"] == "duplicate" and item["duplicate_of"] == "packet-b-candidate-2"

    code, result = _run(capsys, "expire", *root, "--older-than-days", "30", "--yes")
    # packet-a-candidate-1 is the only pending candidate left that is older than 30 days.
    assert result["written"] == {"expired": 1}
    code, shown = _run(capsys, "show", *root)
    assert shown["pending"] == 0


def test_reconcile_new_candidates_keeps_reviews_and_marks_cross_packet_duplicates(project: Path) -> None:
    paths = HarnessPaths(project_root=project)
    previous = [
        _candidate_dict("packet-d", 1, "Rejected earlier.", status="rejected", age_days=5) | {"review_note": "noise"},
        _candidate_dict("packet-d", 2, "Still pending.", age_days=7),
    ]
    fresh = [
        PromotionCandidate.from_dict(_candidate_dict("packet-d", 1, "Still pending.")),
        PromotionCandidate.from_dict(_candidate_dict("packet-d", 2, "Rejected earlier.")),
        PromotionCandidate.from_dict(_candidate_dict("packet-d", 3, "Hermes keeps the wiki in sync.")),
        PromotionCandidate.from_dict(_candidate_dict("packet-d", 4, "Brand new claim.")),
    ]

    payload = reconcile_new_candidates(paths=paths, packet_id="packet-d", candidates=fresh, previous=previous, now=NOW)

    assert [item["status"] for item in payload] == ["pending", "rejected", "duplicate", "pending"]
    assert payload[1]["review_note"] == "noise"
    assert payload[0]["created_at"] == previous[1]["created_at"]
    assert payload[3]["created_at"] == NOW.isoformat()
    assert payload[2]["duplicate_of"] in {"packet-a-candidate-1", "packet-b-candidate-1"}


def test_refinalizing_a_packet_keeps_a_rejection(tmp_path: Path) -> None:
    from agent_context_substrate.artifact_pipeline import export_promotion_candidates, update_promotion_candidate_status
    from agent_context_substrate.atoms import ClaimAtom, atom_content_key

    paths = HarnessPaths(project_root=tmp_path / "project", home_dir=tmp_path / "home")
    atom_dir = paths.project_root / "data" / "atoms"
    atom_dir.mkdir(parents=True)
    claims = [
        ClaimAtom(
            atom_id=f"p1-claim-{index}",
            text=text,
            type="design_claim",
            subjects=[],
            source_refs=["packet:p1#micro-1"],
            confidence=0.7,
            status="active",
            first_seen="",
            last_seen="",
            supports=[],
            contradicts=[],
            supersedes=[],
            content_key=atom_content_key("claim", text),
        )
        for index, text in enumerate(["Noise the reviewer rejected", "Keep evidence ids on every claim"], start=1)
    ]
    (atom_dir / "claims.jsonl").write_text("".join(json.dumps(claim.to_dict()) + "\n" for claim in claims), encoding="utf-8")

    json_path, _ = export_promotion_candidates(packet_id="p1", paths=paths)
    first = json.loads(json_path.read_text(encoding="utf-8"))
    rejected_id = next(item["candidate_id"] for item in first if item["proposed_change"].startswith("Noise"))
    update_promotion_candidate_status(paths=paths, candidate_id=rejected_id, action="reject", note="noise")

    json_path, _ = export_promotion_candidates(packet_id="p1", paths=paths)
    second = {item["proposed_change"]: item for item in json.loads(json_path.read_text(encoding="utf-8"))}

    assert second["Noise the reviewer rejected"]["status"] == "rejected"
    assert second["Noise the reviewer rejected"]["review_note"] == "noise"
    assert second["Keep evidence ids on every claim"]["status"] == "pending"
    assert second["Keep evidence ids on every claim"]["created_at"] == next(
        item["created_at"] for item in first if item["proposed_change"].startswith("Keep")
    )


def test_legacy_candidates_age_from_ledger_and_keep_it_after_a_rewrite(tmp_path: Path) -> None:
    from agent_context_substrate.review_queue import ReviewPlan, apply_review_plan

    root = tmp_path / "acs"
    legacy = [
        {key: value for key, value in _candidate_dict("sess-1", index, f"Legacy claim {index}.").items() if key != "created_at"}
        for index in (1, 2)
    ]
    _write_packet(root, "sess-1", legacy)
    finalized = NOW - timedelta(days=60)
    ledger = root / "data" / "index" / "session_ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({"session_finalize": {"sess-1": {"session_id": "sess-1", "updated_at": finalized.isoformat()}}}),
        encoding="utf-8",
    )
    paths = HarnessPaths(project_root=root)

    items = load_queue(paths)
    assert {item.queued_at for item in items} == {finalized}

    plan = ReviewPlan()
    plan.add(items[0], "rejected")
    apply_review_plan(paths, plan)
    ledger.unlink()  # the age must now come from the stamped created_at, not the fresh file time

    ages = {item.candidate_id: item.queued_at for item in load_queue(paths)}
    assert ages == {"sess-1-candidate-1": finalized, "sess-1-candidate-2": finalized}
