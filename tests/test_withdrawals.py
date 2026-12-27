from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json

import pytest

from agent_context_substrate.atom_lifecycle import (
    lifecycle_ledger_path,
    propose_atom_revision,
    review_atom_revision,
)
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.withdrawals import withdrawn_sources

OLD = "Retain the local index"
NEW = "Regenerate the local index"
FINAL = "Export the local index"
T1 = datetime(2026, 12, 1, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 2, tzinfo=timezone.utc)
T3 = datetime(2026, 12, 3, tzinfo=timezone.utc)
T4 = datetime(2026, 12, 4, tzinfo=timezone.utc)


def _write_claims(paths: HarnessPaths, *rows: dict) -> None:
    path = paths.data_dir / "atoms" / "claims.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _propose(paths, target, *, kind="retract", new_text=None, ref="codex-thread:correction#messages=23", when=T1):
    event, created = propose_atom_revision(
        paths=paths,
        kind=kind,
        target=target,
        new_text=new_text,
        evidence_refs=[ref],
        event_time=when.isoformat(),
        reason="Confirmed in review",
        now=when,
    )
    assert created
    return event


def _review(paths, event, *, when=T2, decision="approved"):
    return review_atom_revision(paths=paths, event_id=event.event_id, decision=decision, now=when)


def test_grouped_target_provenance_survives_reextraction_and_excludes_correction(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path)
    _write_claims(
        paths,
        {
            "atom_id": "an-export-key-claim-1",
            "text": OLD,
            "session_id": "original",
            "source_refs": ["codex-thread:original#messages=11,12,13", "hermes-session:third#messages=70"],
            "evidence_message_ids": [12],
        },
        {
            "atom_id": "another-export-key-claim-5",
            "text": "ＲＥＴＡＩＮ  the local index!",
            "source_refs": ["packet:another-export-key#micro-5", "claude-session:second#messages=80,81"],
            "evidence_message_ids": [81],
        },
    )
    assert withdrawn_sources(paths) == {}
    event = _propose(paths, "an-export-key-claim-1", kind="revise", new_text=NEW)
    assert withdrawn_sources(paths) == {}
    _write_claims(
        paths,
        {"atom_id": "an-export-key-claim-1", "text": NEW, "session_id": "correction", "evidence_message_ids": [23]},
    )
    assert _review(paths, event) == "approved"
    withdrawn = withdrawn_sources(paths)
    assert list(withdrawn) == ["original", "second", "third"]
    assert withdrawn["original"].message_ids == frozenset({12})
    assert withdrawn["second"].message_ids == frozenset({81})
    assert withdrawn["third"].message_ids == frozenset({70})
    assert withdrawn["original"].rows == [("retain the local index", [12])]
    assert withdrawn["original"].texts == ("retain the local index",)
    assert withdrawn["original"].blocks(iter([12]), "a paraphrase")
    assert withdrawn["original"].blocks([13], "Earlier: ＲＥＴＡＩＮ   the local index!")
    assert withdrawn["original"].blocks([], "An unattributed summary")
    assert not withdrawn["original"].blocks([13], "A separate passage")
    assert withdrawn_sources(paths, as_of=T1.isoformat()) == {}
    assert withdrawn_sources(paths, as_of=T2.isoformat()) == withdrawn


def test_synthetic_replacements_are_withdrawn_only_after_their_own_revision(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path)
    _write_claims(paths, {"atom_id": "a", "text": OLD, "session_id": "first", "evidence_message_ids": [5]})
    first = _propose(paths, "a", kind="revise", new_text=NEW, ref="codex-thread:second#messages=14")
    assert _review(paths, first, when=T1) == "approved"
    second = _propose(
        paths, first.new_key, kind="revise", new_text=FINAL, ref="codex-thread:third#messages=26", when=T2
    )
    assert _review(paths, second, when=T3) == "approved"
    assert set(withdrawn_sources(paths, as_of=T2.isoformat())) == {"first"}
    withdrawn = withdrawn_sources(paths)
    assert set(withdrawn) == {"first", "second"}
    assert withdrawn["second"].rows == [("regenerate the local index", [14])]

    restore = _propose(
        paths, second.new_key, kind="revise", new_text=OLD, ref="codex-thread:fourth#messages=39", when=T4
    )
    assert _review(paths, restore, when=T4) == "approved"
    assert set(withdrawn_sources(paths)) == {"second", "third"}


@pytest.mark.parametrize("legacy", [False, True])
def test_approved_correction_sharing_an_id_requires_the_exact_single_current_row(tmp_path, legacy):
    paths = HarnessPaths(project_root=tmp_path)
    _write_claims(paths, {"atom_id": "a", "text": OLD, "session_id": "same", "evidence_message_ids": [9]})
    first = _propose(paths, "a", kind="revise", new_text=NEW, ref="codex-thread:same#messages=9")
    assert _review(paths, first) == "approved"
    if legacy:
        ledger_path = lifecycle_ledger_path(paths)
        records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
        for key in ("target_text", "target_sources", "target_atom_ids"):
            records[0].pop(key)
        ledger_path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    removed = withdrawn_sources(paths)["same"]
    assert not removed.blocks([9], NEW)
    for text in [OLD, NEW.lower(), f"{NEW}. {OLD}", "An unrelated paragraph", NEW + " more"]:
        assert removed.blocks([9], text)
    assert removed.blocks([9, 11], NEW)
    assert removed.blocks([], NEW)
    next_event = _propose(paths, first.new_key, kind="revise", new_text=FINAL,
                          ref="codex-thread:same#messages=11", when=T3)
    assert _review(paths, next_event, when=T3) == "approved"
    assert withdrawn_sources(paths)["same"].blocks([9], NEW)
    assert not withdrawn_sources(paths, as_of=T2.isoformat())["same"].blocks([9], NEW)


def test_only_the_approved_replacement_can_repeat_a_withdrawn_phrase(tmp_path):
    paths = HarnessPaths(project_root=tmp_path)
    replacement = f"Prohibited: {OLD}."
    _write_claims(paths, {"atom_id": "a", "text": OLD, "session_id": "first", "evidence_message_ids": [5]})
    first = _propose(paths, "a", kind="revise", new_text=replacement, ref="codex-thread:first#messages=14")
    assert _review(paths, first, when=T1) == "approved"
    removed = withdrawn_sources(paths)["first"]
    assert not removed.blocks([14], replacement)
    assert removed.blocks([5], replacement)
    assert removed.blocks([14], OLD)
    assert removed.blocks([14], replacement + " Then " + OLD)
    assert removed.blocks([15], replacement)
    assert removed.blocks([5, 14], replacement)
    second = _propose(paths, first.new_key, kind="revise", new_text=NEW, ref="codex-thread:first#messages=26", when=T2)
    assert _review(paths, second, when=T3) == "approved"
    assert withdrawn_sources(paths)["first"].blocks([14], replacement)
    assert not withdrawn_sources(paths, as_of=T2.isoformat())["first"].blocks([14], replacement)


def test_legacy_ledger_uses_surviving_raw_refs_without_guessing_from_reused_atom_ids(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path)
    old_id = "misleading-session-claim-1"
    _write_claims(
        paths, {"atom_id": old_id, "text": OLD, "source_refs": ["codex-thread:actual-session#messages=11,22"]}
    )
    event = _propose(paths, old_id, ref="codex-thread:misleading-session#messages=36")
    assert _review(paths, event) == "approved"
    ledger_path = lifecycle_ledger_path(paths)
    proposal, review = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    proposal.pop("target_sources")
    proposal.pop("target_text")
    ledger = "\n".join(map(json.dumps, [proposal, review])) + "\n"
    ledger_path.write_text(ledger, encoding="utf-8")

    withdrawn = withdrawn_sources(paths)
    assert list(withdrawn) == ["actual-session"]
    assert withdrawn["actual-session"].rows == [("retain the local index", [11, 22])]

    _write_claims(
        paths,
        {
            "atom_id": old_id,
            "text": NEW,
            "content_key": event.target_key,
            "session_id": "misleading-session",
            "evidence_message_ids": [36],
        },
    )
    assert withdrawn_sources(paths) == {}
    assert ledger_path.read_text(encoding="utf-8") == ledger


@pytest.mark.parametrize(
    "problem",
    [None, "moved_atom", "duplicate_atom", "foreign_source", "ambiguous_adapter", "bad_ids", "newer_packet", "snapshot"],
)
def test_legacy_packet_fallback_requires_original_atom_and_independent_raw_provenance(
    tmp_path: Path, problem: str | None,
) -> None:
    paths = HarnessPaths(project_root=tmp_path)
    packet_id = "separate-packet-key"
    atom_id = f"{packet_id}-claim-1"
    _write_claims(paths, {"atom_id": atom_id, "text": OLD})
    event = _propose(paths, atom_id)
    assert _review(paths, event) == "approved"
    ledger_path = lifecycle_ledger_path(paths)
    proposal, review = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    if problem != "snapshot":
        proposal.pop("target_sources")
    ledger_path.write_text("\n".join(map(json.dumps, [proposal, review])) + "\n", encoding="utf-8")
    _write_claims(paths)

    item = {"text": OLD, "evidence_message_ids": [22], "confidence": 0.8}
    claims = [item]
    if problem == "moved_atom":
        claims.insert(0, {**item, "text": "Run an unrelated check"})
    if problem == "duplicate_atom":
        claims.append(item)
    micro = {
        "micro_id": f"{packet_id}-micro-1",
        "session_id": "original",
        "message_ids": [11, 22],
        "recovery_summary": "",
        "knowledge_summary": "",
        "retrieval_summary": "",
        "claims": claims,
        "provenance": {
            "session_id": "original",
            "message_ids": [11, 22],
            "source": "codex",
            "started_at": None,
            "ended_at": None,
            "title": None,
        },
        "metadata": {
            "mode": "heuristic",
            "schema_version": "micro_summary_v2",
            "input_hash": "synthetic",
            "created_at": (T2 if problem == "newer_packet" else T1).isoformat(),
        },
    }
    summary_dir = paths.exports_dir / "summaries"
    summary_dir.mkdir(parents=True)
    (summary_dir / f"{packet_id}-micro-v2.json").write_text(json.dumps(micro), encoding="utf-8")
    raw = {
        "session": {"id": "unrelated" if problem == "foreign_source" else "original", "source": "codex"},
        "messages": [{"id": 11}, {"id": 33 if problem == "bad_ids" else 22}],
    }
    raw_dir = paths.exports_dir / "raw" / "codex"
    raw_dir.mkdir(parents=True)
    (raw_dir / "original.json").write_text(json.dumps(raw), encoding="utf-8")
    if problem == "ambiguous_adapter":
        raw_dir = paths.exports_dir / "raw" / "claude"
        raw_dir.mkdir()
        (raw_dir / "original.json").write_text("{}", encoding="utf-8")

    withdrawn = withdrawn_sources(paths)
    if problem is None:
        assert list(withdrawn) == ["original"]
        assert withdrawn["original"].rows == [("retain the local index", [22])]
    else:
        assert withdrawn == {}

    # Re-extraction can recycle a packet-local ordinal. Only the independently
    # verified sources of the original claim should be retired.
    _write_claims(paths, {"atom_id": atom_id, "text": NEW, "session_id": "other", "evidence_message_ids": [77]})
    assert withdrawn_sources(paths) == withdrawn


def test_pending_rejected_stale_and_conflicting_approvals_leave_other_sources_visible(tmp_path: Path) -> None:
    paths = HarnessPaths(project_root=tmp_path)
    _write_claims(
        paths,
        {"atom_id": "a", "text": OLD, "session_id": "stale", "evidence_message_ids": [1]},
        {"atom_id": "b", "text": NEW, "session_id": "approved", "evidence_message_ids": [2]},
        {"atom_id": "c", "text": FINAL, "session_id": "rejected", "evidence_message_ids": [3]},
        {"atom_id": "d", "text": "Start over", "session_id": "pending", "evidence_message_ids": [4]},
    )
    conflict = _propose(paths, "b", kind="revise", new_text="Use the backup index", ref="codex-thread:conflict#messages=9")
    approved = _propose(paths, "b", kind="tombstone", when=T2)
    assert _review(paths, approved) == "approved"
    assert _review(paths, conflict) == "conflict"
    stale = _propose(paths, "a", kind="revise", new_text=NEW)
    assert _review(paths, stale) == "stale"
    rejected = _propose(paths, "c")
    assert _review(paths, rejected, decision="rejected") == "rejected"
    _propose(paths, "d")
    assert set(withdrawn_sources(paths)) == {"approved"}
