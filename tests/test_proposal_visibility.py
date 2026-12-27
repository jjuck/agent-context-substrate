from datetime import datetime, timezone
import json

import pytest

from agent_context_substrate.artifact_pipeline import append_applied_wiki_patch_log, export_revision_promotion_candidates
from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.atoms import atom_content_key
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.retrieval_graph import GraphFilter
from agent_context_substrate.retrieval_ids import decode_hit_id, encode_hit_id
from agent_context_substrate.topic_map import build_topic_map, export_topic_map
from agent_context_substrate.wiki_patches import WikiPatchApplyResult, WikiPatchOperation, WikiPatchProposal


@pytest.fixture
def proposals(tmp_path):
    paths = HarnessPaths(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    promotions = paths.data_dir / "promotions" / "packet.json"
    patches = paths.data_dir / "wiki_patches" / "packet.json"
    journal = patches.with_name("applied.jsonl")
    promotions.parent.mkdir(parents=True)
    patches.parent.mkdir()

    candidates = [
        {"candidate_id": name, "packet_id": "packet", "status": "pending",
         "proposed_change": text, "evidence": evidence}
        for name, text, evidence in [
            ("target", "saffronflag", ["claim:destination"]),
            ("other", "cobaltflag", []),
        ]
    ]
    promotions.write_text(json.dumps(candidates), encoding="utf-8")
    operations = [
        {"patch_id": f"packet-patch-{number}", "candidate_id": "other", "candidate_ids": ids,
         "rationale": f"Apply {term}", "evidence": [], "status": "proposed"}
        for number, term, ids in [
            (1, "saffronflag", ["other", "target"]),
            (2, "cobaltflag", ["other"]),
        ]
    ]
    patches.write_text(json.dumps({"packet_id": "packet", "operations": operations}), encoding="utf-8")
    rows = [
        {"patch_id": operation["patch_id"], "packet_id": "packet", "candidate_id": operation["candidate_id"],
         "candidate_ids": operation["candidate_ids"], "target": f"concepts/{term}.md",
         "created_at": "2026-04-01T06:00:00Z", "operation": "insert_claim_block"}
        for operation, term in zip(operations, ["saffronflag", "cobaltflag"], strict=True)
    ]
    _write_rows(journal, rows)
    return paths, promotions, candidates, journal, rows


def _write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _roots(paths):
    return {"project_root": paths.project_root, "wiki_root": paths.wiki_root}


def _search(paths, query="saffronflag", **options):
    return search_knowledge(query, backend="lexical", limit=20, **_roots(paths), **options)


def _retract_atom(paths):
    claim_path = paths.data_dir / "atoms" / "claims.jsonl"
    claim_path.parent.mkdir()
    _write_rows(claim_path, [{"atom_id": "destination", "text": "saffronflag", "type": "design_claim"}])
    now = datetime(2026, 4, 1, 9, tzinfo=timezone.utc)
    event, _ = propose_atom_revision(
        paths=paths, kind="retract", target="destination", reason="Operator withdrew the destination",
        evidence_refs=["codex-thread:review#messages=31"], event_time=now.isoformat(), now=now,
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=now)


@pytest.mark.parametrize("retire", ["supersede-promotion", "retract-atom"])
def test_default_search_and_saved_opens_hide_retired_proposal_evidence(proposals, retire):
    paths, promotions, candidates, _, _ = proposals
    before = _search(paths)
    kinds = {"promotion_candidate", "wiki_patch", "applied_patch"}
    assert {hit.source_type for hit in before} == kinds
    if retire == "supersede-promotion":
        candidates[0]["status"] = "superseded"
        promotions.write_text(json.dumps(candidates), encoding="utf-8")
    else:
        _retract_atom(paths)
        assert kinds <= {hit.source_type for hit in _search(paths, as_of="2026-04-01T07:00:00Z")}

    assert not _search(paths)
    assert {hit.source_type for hit in _search(paths, "cobaltflag")} == kinds
    assert kinds <= {hit.source_type for hit in _search(paths, include_history=True)}
    for hit in before:
        with pytest.raises(ValueError, match="superseded|withdrawn|corrected"):
            expand_hit(hit.hit_id, **_roots(paths))
        assert "saffronflag" in expand_hit(hit.hit_id, **_roots(paths), include_history=True).content


def test_saved_applied_hits_verify_row_after_journal_lines_shift(proposals):
    paths, _, _, journal, rows = proposals
    hit = next(hit for hit in _search(paths) if hit.source_type == "applied_patch")
    same_patch_later = {**rows[0], "created_at": "2026-04-02T06:00:00Z", "target": "other.md"}
    _write_rows(journal, [same_patch_later, rows[1], rows[0]])
    detail = expand_hit(hit.hit_id, **_roots(paths))
    assert json.loads(detail.content) == rows[0]
    assert detail.metadata["line_index"] == 2

    # Older saved hit IDs carried packet/candidate/patch identifiers and line number only.
    legacy = decode_hit_id(hit.hit_id)
    legacy.pop("record_digest", None)
    _write_rows(journal, [rows[1], rows[0]])
    assert json.loads(expand_hit(encode_hit_id(legacy), **_roots(paths)).content) == rows[0]

    _write_rows(journal, [same_patch_later, rows[1]])
    with pytest.raises(ValueError, match="no longer matches"):
        expand_hit(hit.hit_id, **_roots(paths), include_history=True)


def test_new_applied_rows_remember_evidence_when_a_packet_reuses_candidate_ids(proposals):
    paths, promotions, candidates, journal, _ = proposals
    _write_rows(journal, [])
    operation = WikiPatchOperation(
        patch_id="packet-patch-1", candidate_id="target", target="concepts/saffronflag.md",
        operation="insert_claim_block", rationale="Apply the destination", evidence=["claim:destination"],
        risk="low", diff={}, status="proposed",
    )
    append_applied_wiki_patch_log(
        paths=paths,
        proposal=WikiPatchProposal("packet-wiki-patch-proposal", "packet", [operation], "proposed"),
        result=WikiPatchApplyResult(False, [operation.patch_id], [], [operation.patch_id]),
    )
    assert json.loads(journal.read_text(encoding="utf-8"))["evidence"] == operation.evidence
    candidates[0].update(evidence=["claim:other-destination"], status="superseded")
    promotions.write_text(json.dumps(candidates), encoding="utf-8")

    saved = next(hit for hit in _search(paths) if hit.source_type == "applied_patch")
    _retract_atom(paths)
    assert not any(hit.source_type == "applied_patch" for hit in _search(paths))
    with pytest.raises(ValueError, match="withdrawn"):
        expand_hit(saved.hit_id, **_roots(paths))
    assert expand_hit(saved.hit_id, **_roots(paths), include_history=True).content


def test_applied_correction_candidate_uses_terminal_event_of_revision_chain(proposals):
    paths, promotions, candidates, _, _ = proposals
    candidates[0]["status"] = "applied"
    promotions.write_text(json.dumps(candidates), encoding="utf-8")
    claim_path = paths.data_dir / "atoms" / "claims.jsonl"
    claim_path.parent.mkdir()
    _write_rows(claim_path, [{"atom_id": "destination", "text": "saffronflag", "type": "design_claim"}])

    def revise(target, replacement, hour):
        now = datetime(2026, 4, 1, hour, tzinfo=timezone.utc)
        event, _ = propose_atom_revision(
            paths=paths, kind="revise", target=target, new_text=replacement,
            evidence_refs=["codex-thread:review#messages=31"], event_time=now.isoformat(), now=now,
            reason="Operator corrected the destination",
        )
        review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=now)

    revise("destination", "topazflag", 7)
    revision_file = export_revision_promotion_candidates(paths=paths)
    correction = json.loads(revision_file.read_text(encoding="utf-8"))
    correction[0]["status"] = "applied"
    revision_file.write_text(json.dumps(correction), encoding="utf-8")
    prior = next(hit for hit in _search(paths, "topazflag") if hit.source_type == "promotion_candidate")

    revise(atom_content_key("claim", "topazflag"), "emeraldflag", 9)
    export_revision_promotion_candidates(paths=paths)
    assert not any(hit.source_type == "promotion_candidate" for hit in _search(paths, "topazflag"))
    assert any(hit.source_type == "promotion_candidate" for hit in _search(paths, "emeraldflag"))
    assert any(hit.hit_id == prior.hit_id for hit in _search(paths, "topazflag", as_of="2026-04-01T08:00:00Z"))
    with pytest.raises(ValueError, match="corrected"):
        expand_hit(prior.hit_id, **_roots(paths))
    assert "topazflag" in expand_hit(prior.hit_id, **_roots(paths), include_history=True).content


@pytest.mark.parametrize("retire", ["supersede-promotion", "retract-atom"])
def test_topic_map_filters_retired_proposal_nodes_before_traversal_and_open(proposals, retire):
    paths, promotions, candidates, _, _ = proposals
    roots = _roots(paths)
    export_topic_map(topic_map=build_topic_map(**roots), project_root=paths.project_root)
    options = {"mode": "graph", "graph_depth": 2}
    patch_hit_types = {"topic_map_node", "topic_map_edge", "topic_map_path"}
    before = [hit for hit in _search(paths, **options) if "packet-patch-1" in hit.provenance[0]]
    assert {hit.source_type for hit in before} == patch_hit_types
    if retire == "supersede-promotion":
        candidates[0]["status"] = "superseded"
        promotions.write_text(json.dumps(candidates), encoding="utf-8")
    else:
        _retract_atom(paths)
        assert _search(paths, **options, graph_filter=GraphFilter(as_of="2026-04-01T07:00:00Z"))

    assert not _search(paths, **options)
    assert not _search(paths)
    live = _search(paths, "cobaltflag", **options)
    assert live and all("packet-patch-1" not in hit.provenance[0] for hit in live)
    assert _search(paths, **options, include_history=True)
    for hit in before:
        with pytest.raises(ValueError, match="superseded|withdrawn|corrected"):
            expand_hit(hit.hit_id, **roots)
        assert expand_hit(hit.hit_id, **roots, include_history=True).content

    real_page = paths.wiki_root / "concepts" / "saffronflag.md"
    real_page.parent.mkdir(parents=True)
    real_page.write_text("# Independently maintained page", encoding="utf-8")
    assert [hit.provenance[0] for hit in _search(paths, **options)] == [
        "topic-map-node:wiki_page:concepts/saffronflag.md",
    ]
