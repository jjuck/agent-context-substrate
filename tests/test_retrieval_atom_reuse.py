from dataclasses import replace
from datetime import datetime, timezone
import json
import os

import pytest

from agent_context_substrate.artifact_pipeline import append_applied_wiki_patch_log
from agent_context_substrate.atom_lifecycle import inactive_atom_refs, propose_atom_revision, review_atom_revision
from agent_context_substrate.atoms import ClaimAtom, atom_content_key
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.promotions import propose_promotion_candidates
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.retrieval_ids import decode_hit_id, encode_hit_id
from agent_context_substrate.search_index import fts5_trigram_available, index_status, rebuild_search_index
from agent_context_substrate.topic_map import build_topic_map, export_topic_map
from agent_context_substrate.wiki_patches import WikiPatchApplyResult, WikiPatchProposal, plan_wiki_patch_proposal


OLD = "Use ivorybucket staging."
NEW = "Use saffronspot staging."
ATOM_ID = "packet-claim-1"


def _row(text):
    return {"atom_id": ATOM_ID, "type": "design_claim", "text": text,
            "source_refs": ["packet:packet#micro-1"], "evidence_message_ids": [5]}


def _write(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.fixture
def project(tmp_path):
    roots = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    paths = HarnessPaths(**roots)
    path = paths.data_dir / "atoms" / "claims.jsonl"
    path.parent.mkdir(parents=True)
    _write(path, _row(OLD))
    return paths, path, roots


def _graph(roots):
    export_topic_map(topic_map=build_topic_map(**roots), project_root=roots["project_root"])


def test_graph_checks_normalized_source_text_even_with_an_obsolete_key(project):
    _, path, roots = project
    _graph(roots)
    original_key = atom_content_key("claim", OLD)
    _write(path, {**_row("USE  ivorybucket staging!"), "content_key": original_key})
    node = next(h for h in search_knowledge("ivorybucket", mode="graph", **roots)
                if h.source_type == "topic_map_node")
    assert OLD in expand_hit(node.hit_id, **roots).content
    _write(path, {**_row(NEW), "content_key": original_key})
    assert not search_knowledge("ivorybucket", mode="graph", **roots)
    with pytest.raises(ValueError, match="replaced"):
        expand_hit(node.hit_id, **roots)


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_changed_statement_with_old_key_cannot_borrow_another_rows_evidence(project, backend):
    _, path, roots = project
    if backend == "hybrid" and not fts5_trigram_available():
        pytest.skip("requires FTS5 trigram")
    bad = {**_row(NEW), "content_key": atom_content_key("claim", OLD)}
    good = {**_row(OLD), "atom_id": "other", "source_refs": ["packet:other#micro-1"]}
    _write(path, bad, good)
    _graph(roots)
    if backend == "hybrid":
        rebuild_search_index(**roots)
    for mode in ("graph", "knowledge"):
        assert not search_knowledge("saffronspot", mode=mode, backend=backend, **roots)
    [hit] = search_knowledge("ivorybucket", backend=backend, **roots)
    assert hit.provenance == ["claim:other", "packet:other#micro-1"]
    assert expand_hit(hit.hit_id, **roots).metadata["atom_ids"] == ["other"]
    _write(path, {**bad, "content_key": atom_content_key("claim", NEW)}, good)
    assert search_knowledge("saffronspot", backend=backend, **roots)


def test_same_statement_new_evidence_does_not_inherit_old_hit_identity(project):
    _, path, roots = project
    [original] = search_knowledge("ivorybucket", **roots)
    _write(path, {**_row(OLD), "source_refs": ["packet:next#micro-2"], "evidence_message_ids": [12]})
    [fresh] = search_knowledge("ivorybucket", **roots)
    assert "packet:next#micro-2" in expand_hit(fresh.hit_id, **roots).hit.provenance
    with pytest.raises(ValueError, match="no longer matches"):
        expand_hit(original.hit_id, **roots)


def _retract(paths):
    when = datetime(2026, 4, 1, 8, tzinfo=timezone.utc)
    event, _ = propose_atom_revision(
        paths=paths, kind="retract", target=ATOM_ID, reason="Withdraw destination",
        evidence_refs=["codex-thread:review#messages=31"], event_time=when.isoformat(), now=when,
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=when)


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_reused_atom_id_never_reopens_a_retired_statement_as_another(project, backend):
    paths, path, roots = project
    _graph(roots)
    if backend == "hybrid":
        if not fts5_trigram_available():
            pytest.skip("requires FTS5 trigram")
        rebuild_search_index(**roots)

    def search(query="ivorybucket", **options):
        return search_knowledge(query, backend=backend, limit=30, **roots, **options)

    [old_atom] = search()
    old_graph = search(mode="graph", graph_depth=2)
    assert {hit.source_type for hit in old_graph} >= {"topic_map_node", "topic_map_edge", "topic_map_path"}
    old_graph = [hit for hit in old_graph if any(f"claim:{ATOM_ID}" in ref for ref in hit.provenance)]
    old_node = next(hit for hit in old_graph if hit.source_type == "topic_map_node")
    _retract(paths)
    assert not search()
    for hit in [old_atom, *old_graph]:
        with pytest.raises(ValueError, match="withdrawn"):
            expand_hit(hit.hit_id, **roots)
    assert OLD in expand_hit(old_atom.hit_id, **roots, include_history=True).content

    _write(path, _row(NEW))
    assert not inactive_atom_refs(paths)
    if backend == "hybrid":
        rebuild_search_index(**roots)
    assert not search()
    assert not search(mode="graph", graph_depth=2)
    [new_atom] = search("saffronspot")
    assert NEW in expand_hit(new_atom.hit_id, **roots).content
    assert OLD in expand_hit(old_node.hit_id, **roots, include_history=True).content
    with pytest.raises(ValueError, match="no longer matches"):
        expand_hit(old_atom.hit_id, **roots, include_history=True)
    for hit in old_graph:
        with pytest.raises(ValueError, match="replaced"):
            expand_hit(hit.hit_id, **roots)

    _graph(roots)
    assert not search()
    renewed = search("saffronspot", mode="graph", graph_depth=2)
    assert NEW in expand_hit(next(hit for hit in renewed if hit.source_type == "topic_map_node").hit_id, **roots).content
    for hit in [old_atom, *old_graph]:
        for history in [False, True]:
            with pytest.raises(ValueError, match="no longer matches"):
                expand_hit(hit.hit_id, **roots, include_history=history)
        old_payload = decode_hit_id(hit.hit_id)
        old_payload.pop("atom_digests", None)
        old_payload.pop("atom_keys", None)
        with pytest.raises(ValueError, match="no longer matches"):
            expand_hit(encode_hit_id(old_payload), **roots)


def test_snapshot_comparison_rejects_old_fts_row_with_unchanged_file_fingerprint(project):
    _, path, roots = project
    if not fts5_trigram_available():
        pytest.skip("requires FTS5 trigram")
    rebuild_search_index(**roots)
    stat = path.stat()
    _write(path, _row(NEW))
    assert path.stat().st_size == stat.st_size
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert index_status(**roots) == "fresh"
    assert search_knowledge("saffronspot", backend="hybrid", **roots)
    assert not search_knowledge("ivorybucket", backend="hybrid", **roots)


def test_partial_replay_of_grouped_atom_reports_only_verified_provenance(project):
    _, path, roots = project
    second = {**_row(OLD), "atom_id": "second-claim", "source_refs": ["packet:second#micro-1"]}
    _write(path, _row(OLD), second)
    [original] = search_knowledge("ivorybucket", **roots)
    _write(path, _row(NEW), second)
    detail = expand_hit(original.hit_id, **roots)
    assert detail.hit.provenance == ["claim:second-claim", "packet:second#micro-1"]
    assert detail.metadata["atom_ids"] == ["second-claim"]
    assert NEW not in detail.content


@pytest.mark.parametrize("legacy", [False, True])
def test_proposals_preserve_evidence_identity_through_atom_and_candidate_slot_reuse(project, legacy):
    paths, path, roots = project
    proposals_path = paths.data_dir / "promotions" / "packet.json"
    proposal_path = paths.data_dir / "wiki_patches" / "packet.json"
    proposals_path.parent.mkdir()
    proposal_path.parent.mkdir()

    def write_proposal(text, target, *, without_keys=False):
        claim = ClaimAtom.from_dict({**_row(text), "subjects": [target], "confidence": 0.9,
                                    "status": "active", "first_seen": "", "last_seen": ""})
        [candidate] = propose_promotion_candidates(packet_id="packet", claims=[claim])
        candidate = replace(candidate, target_page=target)
        if without_keys:
            candidate = replace(candidate, evidence_atom_keys={})
        proposals_path.write_text(json.dumps([candidate.to_dict()]), encoding="utf-8")
        proposal = plan_wiki_patch_proposal(packet_id="packet", candidates=[candidate], wiki_root=paths.wiki_root)
        proposal = WikiPatchProposal.from_dict(proposal.to_dict())
        proposal_path.write_text(json.dumps(proposal.to_dict()), encoding="utf-8")
        [operation] = proposal.operations
        append_applied_wiki_patch_log(
            paths=paths, proposal=proposal,
            result=WikiPatchApplyResult(False, [operation.patch_id], [], [operation.patch_id]),
        )
        return operation

    def search(query, **options):
        return search_knowledge(query, limit=40, backend="lexical", **roots, **options)

    kinds = {"promotion_candidate", "wiki_patch", "applied_patch"}
    old_operation = write_proposal(OLD, "ivorybucket", without_keys=legacy)
    assert bool(old_operation.evidence_atom_keys) is not legacy
    old = [hit for hit in search("ivorybucket") if hit.source_type in kinds]
    assert {hit.source_type for hit in old} == kinds
    _retract(paths)
    _write(path, _row(NEW))
    _graph(roots)
    assert not search("ivorybucket")
    assert not search("ivorybucket", mode="graph", graph_depth=2)
    for hit in old:
        with pytest.raises(ValueError, match="corrected|withdrawn"):
            expand_hit(hit.hit_id, **roots)
        assert "ivorybucket" in expand_hit(hit.hit_id, **roots, include_history=True).content.casefold()

    fresh_operation = write_proposal(NEW, "saffronspot")
    assert fresh_operation.evidence_atom_keys == {f"claim:{ATOM_ID}": [atom_content_key("claim", NEW)]}
    journal = paths.data_dir / "wiki_patches" / "applied.jsonl"
    assert json.loads(journal.read_text(encoding="utf-8").splitlines()[-1])["evidence_atom_keys"] == (
        fresh_operation.evidence_atom_keys
    )
    assert not search("ivorybucket")
    assert not search("ivorybucket", mode="graph", graph_depth=2)
    _graph(roots)
    assert not search("ivorybucket")
    assert {hit.source_type for hit in search("saffronspot")} >= kinds | {"atom"}
    for hit in old:
        with pytest.raises(ValueError, match="no longer matches|withdrawn"):
            expand_hit(hit.hit_id, **roots)
