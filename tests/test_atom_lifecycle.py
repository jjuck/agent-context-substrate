from __future__ import annotations

from pathlib import Path
import json

import pytest

from agent_context_substrate.atom_lifecycle import (
    compute_atom_state,
    lifecycle_ledger_path,
    materialize_atom_state,
    propose_atom_revision,
    review_atom_revision,
)
from agent_context_substrate.atoms import atom_content_key
from agent_context_substrate.paths import HarnessPaths

T0 = "2026-12-01T09:00:00+00:00"
T1 = "2026-12-02T09:00:00+00:00"
T2 = "2026-12-03T09:00:00+00:00"


def _paths(tmp_path: Path, name: str = "project") -> HarnessPaths:
    return HarnessPaths(project_root=tmp_path / name, home_dir=tmp_path / "home")


def _write_atoms(paths: HarnessPaths, *, claims: list[tuple[str, str]] = (), decisions: list[tuple[str, str]] = ()):
    atom_dir = paths.project_root / "data" / "atoms"
    atom_dir.mkdir(parents=True, exist_ok=True)
    for filename, kind, rows in (("claims.jsonl", "claim", claims), ("decisions.jsonl", "decision", decisions)):
        lines = [
            json.dumps({"atom_id": atom_id, "text": text, "content_key": atom_content_key(kind, text)})
            for atom_id, text in rows
        ]
        (atom_dir / filename).write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def _write_raw_codex(paths: HarnessPaths, thread_id: str, roles: dict[int, str]) -> None:
    raw = paths.project_root / "data" / "exports" / "raw" / "codex" / f"{thread_id}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(
        json.dumps({"messages": [{"id": key, "role": value} for key, value in roles.items()]}), encoding="utf-8"
    )


A = atom_content_key("claim", "Use JSON for the topic map")
B = atom_content_key("claim", "Use SQLite for the topic map")


def _revise_a_to_b(paths: HarnessPaths, *, event_time: str = T1, evidence: str = "codex-thread:t1#messages=1"):
    return propose_atom_revision(
        paths=paths,
        kind="revise",
        target=A,
        new_text="Use SQLite for the topic map",
        evidence_refs=[evidence],
        event_time=event_time,
        reason="user corrected the storage choice",
    )


def test_same_meaning_from_two_sessions_is_one_current_atom(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map"), ("p2-claim-3", "use json for the topic map.")])

    state = compute_atom_state(paths)

    assert list(state.atoms) == [A]
    assert state.atoms[A].atom_ids == ["p1-claim-1", "p2-claim-3"]


def test_approved_correction_supersedes_and_keeps_history(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map")])
    event, created = _revise_a_to_b(paths)

    assert created is True
    assert compute_atom_state(paths).status_of(A) == "active"  # nothing applies before review

    assert review_atom_revision(paths=paths, event_id=event.event_id, decision="approved") == "approved"
    state_path, state = materialize_atom_state(paths)

    assert state.status_of(A) == "superseded"
    assert state.atoms[A].superseded_by == B
    assert state.atoms[B].status == "active"
    assert state.atoms[B].supersedes == [A]
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["atoms"][A]["status"] == "superseded"
    assert saved["events"][event.event_id]["status"] == "approved"


def test_reproposing_the_same_event_is_idempotent(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map")])

    first, _ = _revise_a_to_b(paths)
    again, created = _revise_a_to_b(paths)

    assert created is False
    assert again == first
    assert len(lifecycle_ledger_path(paths).read_text(encoding="utf-8").splitlines()) == 1


def test_late_older_evidence_cannot_undo_an_approved_correction(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map")])
    correction, _ = _revise_a_to_b(paths, event_time=T1)
    review_atom_revision(paths=paths, event_id=correction.event_id, decision="approved")

    # An older message (T0) asserting JSON again is processed late.
    late, _ = propose_atom_revision(
        paths=paths,
        kind="revise",
        target=B,
        new_text="Use JSON for the topic map",
        evidence_refs=["codex-thread:t0#messages=4"],
        event_time=T0,
        reason="late worker",
    )

    assert review_atom_revision(paths=paths, event_id=late.event_id, decision="approved") == "stale"
    state = compute_atom_state(paths)
    assert state.status_of(B) == "active"
    assert state.status_of(A) == "superseded"


def test_concurrent_corrections_on_one_base_revision_conflict_instead_of_overwriting(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map")])
    first, _ = _revise_a_to_b(paths, event_time=T1)
    second, _ = propose_atom_revision(
        paths=paths,
        kind="revise",
        target=A,
        new_text="Use Parquet for the topic map",
        evidence_refs=["codex-thread:t2#messages=1"],
        event_time=T2,
        reason="another session",
    )
    assert first.base_revision == second.base_revision == 0

    assert review_atom_revision(paths=paths, event_id=second.event_id, decision="approved") == "approved"
    assert review_atom_revision(paths=paths, event_id=first.event_id, decision="approved") == "conflict"

    state = compute_atom_state(paths)
    assert state.atoms[A].superseded_by == atom_content_key("claim", "Use Parquet for the topic map")
    assert B not in state.atoms


def test_decision_revision_needs_user_or_tool_evidence(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, decisions=[("p1-decision-1", "Ship on Friday")])
    _write_raw_codex(paths, "t1", {1: "user", 2: "assistant"})
    target = atom_content_key("decision", "Ship on Friday")

    guessed, _ = propose_atom_revision(
        paths=paths, kind="revise", target=target, new_text="Ship on Monday",
        evidence_refs=["codex-thread:t1#messages=2"], event_time=T1, reason="assistant inferred it",
    )
    assert guessed.source_kind == "assistant"
    with pytest.raises(ValueError, match="assistant evidence only"):
        review_atom_revision(paths=paths, event_id=guessed.event_id, decision="approved")
    assert compute_atom_state(paths).event_status[guessed.event_id] == "proposed"

    stated, _ = propose_atom_revision(
        paths=paths, kind="revise", target=target, new_text="Ship on Monday",
        evidence_refs=["codex-thread:t1#messages=1"], event_time=T1, reason="user said so",
    )
    assert stated.source_kind == "user"
    assert review_atom_revision(paths=paths, event_id=stated.event_id, decision="approved") == "approved"


def test_proposals_need_evidence_and_a_known_target_in_this_project(tmp_path: Path) -> None:
    project = _paths(tmp_path, "project")
    other = _paths(tmp_path, "other")
    _write_atoms(project, claims=[("p1-claim-1", "Use JSON for the topic map")])
    _write_atoms(other, claims=[("o1-claim-1", "Unrelated")])

    with pytest.raises(ValueError, match="evidence"):
        propose_atom_revision(
            paths=project, kind="retract", target=A, evidence_refs=[], event_time=T1, reason="r"
        )
    with pytest.raises(KeyError):
        propose_atom_revision(
            paths=other, kind="retract", target=A, evidence_refs=["x"], event_time=T1, reason="r"
        )
    assert not lifecycle_ledger_path(other).exists()


def test_target_can_be_named_by_atom_id_and_retract_tombstone_apply(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map"), ("p1-claim-2", "Old secret")])
    retract, _ = propose_atom_revision(
        paths=paths, kind="retract", target="p1-claim-1", evidence_refs=["x"], event_time=T1, reason="wrong"
    )
    tombstone, _ = propose_atom_revision(
        paths=paths, kind="tombstone", target="p1-claim-2", evidence_refs=["x"], event_time=T1, reason="forget"
    )
    review_atom_revision(paths=paths, event_id=retract.event_id, decision="approved")
    review_atom_revision(paths=paths, event_id=tombstone.event_id, decision="rejected")

    state = compute_atom_state(paths)
    assert state.status_of(A) == "retracted"
    assert state.status_of(atom_content_key("claim", "Old secret")) == "active"
    assert state.event_status[tombstone.event_id] == "rejected"
    with pytest.raises(ValueError, match="already rejected"):
        review_atom_revision(paths=paths, event_id=tombstone.event_id, decision="approved")


def test_fold_is_deterministic_and_leaves_extracted_atoms_untouched(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map")])
    claims_path = paths.project_root / "data" / "atoms" / "claims.jsonl"
    before = claims_path.read_bytes()
    event, _ = _revise_a_to_b(paths)
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")

    first = materialize_atom_state(paths)[0].read_bytes()
    second = materialize_atom_state(paths)[0].read_bytes()

    assert first == second
    assert claims_path.read_bytes() == before


def test_atom_revisions_cli_round_trip(tmp_path: Path, capsys) -> None:
    from agent_context_substrate import cli

    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("p1-claim-1", "Use JSON for the topic map")])
    root = ["--project-root", str(paths.project_root)]

    assert cli.main([
        "atom-revisions", "propose", "--kind", "revise", "--target", "p1-claim-1",
        "--new-text", "Use SQLite for the topic map", "--evidence", "codex-thread:t1#messages=1",
        "--event-time", T1, "--reason", "user corrected it", *root,
    ]) == 0
    event_id = capsys.readouterr().out.splitlines()[0].removeprefix("event_id=")

    assert cli.main(["atom-revisions", "list", "--status", "proposed", *root]) == 0
    assert event_id in capsys.readouterr().out
    assert cli.main(["atom-revisions", "approve", "--event-id", event_id, *root]) == 0
    assert "status=approved" in capsys.readouterr().out
    assert cli.main(["atom-revisions", "state", *root]) == 0
    saved = json.loads((paths.project_root / "data" / "atoms" / "state.json").read_text(encoding="utf-8"))
    assert saved["atoms"][A]["status"] == "superseded"
    assert cli.main(["atom-revisions", "approve", "--event-id", "rev-missing", *root]) == 1


def test_older_revision_cannot_resurrect_a_newer_tombstone(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("a1", "Use JSON for the topic map"), ("b1", "Use SQLite for the topic map")])
    tomb, _ = propose_atom_revision(
        paths=paths, kind="tombstone", target=B, evidence_refs=["codex-thread:t1#messages=5"], event_time=T2,
        reason="dropped",
    )
    assert review_atom_revision(paths=paths, event_id=tomb.event_id, decision="approved") == "approved"
    late, _ = _revise_a_to_b(paths, event_time=T1)

    assert review_atom_revision(paths=paths, event_id=late.event_id, decision="approved") == "stale"
    state = compute_atom_state(paths)
    assert state.atoms[B].status == "tombstoned"
    assert state.atoms[A].status == "active"  # the target is left untouched too


def test_newer_revision_may_reactivate_an_older_tombstone(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _write_atoms(paths, claims=[("a1", "Use JSON for the topic map"), ("b1", "Use SQLite for the topic map")])
    tomb, _ = propose_atom_revision(
        paths=paths, kind="tombstone", target=B, evidence_refs=["codex-thread:t1#messages=5"], event_time=T0,
        reason="dropped",
    )
    review_atom_revision(paths=paths, event_id=tomb.event_id, decision="approved")
    newer, _ = _revise_a_to_b(paths, event_time=T1)

    assert review_atom_revision(paths=paths, event_id=newer.event_id, decision="approved") == "approved"
    assert compute_atom_state(paths).atoms[B].status == "active"

