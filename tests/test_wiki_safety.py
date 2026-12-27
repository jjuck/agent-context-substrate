from __future__ import annotations

import json

import pytest

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.atoms import atom_content_key
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.wiki_compile import Draft
from agent_context_substrate.wiki_evidence import Note, TopicEvidence
from agent_context_substrate.wiki_publish import PublishRefused, publish, recover_compile_publications
from agent_context_substrate.wiki_review import compile_review_items, reconcile_evidence, stale_wiki_pages
from agent_context_substrate.wiki_topics import WikiTopic, save_topic
from agent_context_substrate.wiki_patches import WikiPatchOperation, WikiPatchProposal, apply_wiki_patch_proposal

OLD = "The sensor threshold is 45."
NEW = "The sensor threshold is 60."


@pytest.fixture
def paths(tmp_path):
    result = HarnessPaths(project_root=tmp_path / "project", wiki_root=tmp_path / "wiki")
    result.wiki_root.mkdir()
    return result


def topic():
    return WikiTopic("Sensor", "Sensor settings", ("sensor",))


def draft(text=OLD):
    return Draft(
        "Sensor",
        "en",
        "> " + text + "[^1]",
        ["packet:s1"],
        "digest",
        "2026-12-21T00:00:00Z",
        {"claims": 10, "removed": 0},
        [],
    )


def correction(paths, kind="revise", approve=True):
    atoms = paths.data_dir / "atoms" / "claims.jsonl"
    atoms.parent.mkdir(parents=True, exist_ok=True)
    atoms.write_text(json.dumps({"atom_id": "a1", "text": OLD}) + "\n", encoding="utf-8")
    event, _ = propose_atom_revision(
        paths=paths,
        kind=kind,
        target=atom_content_key("claim", OLD),
        new_text=NEW if kind == "revise" else None,
        evidence_refs=["user:correction-1"],
        event_time="2026-12-21T01:00:00Z",
        reason="Threshold corrected",
    )
    if approve:
        assert review_atom_revision(paths=paths, event_id=event.event_id, decision="approved") == "approved"
    return event


def test_unapproved_revision_does_not_withhold_page(paths):
    publish(paths, topic(), draft())
    correction(paths, approve=False)
    assert stale_wiki_pages(paths) == set()


def test_correction_reverse_reference_withholds_until_rebuilt(paths):
    publish(paths, topic(), draft())
    event = correction(paths)
    assert stale_wiki_pages(paths) == {(paths.wiki_root / "Sensor.md").resolve()}
    items = compile_review_items(paths)
    assert items[0]["event_id"] == event.event_id
    assert items[0]["old_text"] == OLD and items[0]["new_text"] == NEW
    with pytest.raises(PublishRefused, match="stale evidence"):
        publish(paths, topic(), draft())
    updated = draft(NEW)
    updated.revision_events = [event.event_id]
    publish(paths, topic(), updated)
    assert stale_wiki_pages(paths) == set()
    assert stale_wiki_pages(paths, as_of="2020-05-01T00:00:00Z") == {(paths.wiki_root / "Sensor.md").resolve()}


def test_an_approved_negative_remains_visible_only_in_its_reconciled_page(paths):
    atoms = paths.data_dir / "atoms" / "claims.jsonl"
    atoms.parent.mkdir(parents=True)
    atoms.write_text(json.dumps({"atom_id": "a1", "text": OLD}) + "\n", encoding="utf-8")
    corrected = f"Disallowed: {OLD}"
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target="a1", new_text=corrected,
        evidence_refs=["user:review"], event_time="2026-05-01T00:00:00Z", reason="Prohibited setting",
    )
    assert review_atom_revision(paths=paths, event_id=event.event_id, decision="approved") == "approved"
    updated = draft(corrected)
    updated.revision_events = [event.event_id]
    publish(paths, topic(), updated)
    assert not stale_wiki_pages(paths)
    page = paths.wiki_root / "Sensor.md"
    page.write_text(page.read_text(encoding="utf-8") + "\n" + OLD + "\n", encoding="utf-8")
    assert stale_wiki_pages(paths) == {page.resolve()}


@pytest.mark.parametrize("kind", ["revise", "retract", "tombstone"])
def test_approved_revision_removes_old_notes_including_late_reads(paths, kind):
    event = correction(paths, kind)
    store = TopicEvidence("Sensor", [Note(1, OLD, OLD, OLD, "2026-12-20", "user", "s1", "durable")])
    before = store.digest
    reconcile_evidence(paths, store)
    assert store.digest != before
    assert all(note.fact != OLD for note in store.notes)
    assert store.revision_events == [event.event_id]
    if kind == "revise":
        assert store.notes[0].fact == NEW
        assert f"atom-revision:{event.event_id}" in store.notes[0].refs
    count = len(store.notes)
    store.notes.append(Note(50, OLD, OLD, OLD, "2026-12-20", "user", "s1", "durable"))
    reconcile_evidence(paths, store)
    assert len(store.notes) == count


def test_sentence_quote_and_status_changes_invalidate_digest():
    store = TopicEvidence("Sensor", [Note(1, OLD, OLD, OLD, "2026-12-20", "user", "s1", "durable")])
    before = store.digest
    store.notes[0].state = "unverified"
    assert before != store.digest


def test_defined_compile_topic_reserves_patch_route(paths):
    save_topic(paths.wiki_root, topic())
    operation = WikiPatchOperation(
        "p", "c", "Sensor.md", "create_page", "r", ["packet:s1"], "low", {"before": "", "after": "# Sensor"}, "proposed"
    )
    result = apply_wiki_patch_proposal(
        proposal=WikiPatchProposal("p", "s1", [operation], "proposed"), wiki_root=paths.wiki_root, dry_run=False
    )
    assert result.skipped_patch_ids == ["p"]
    assert not (paths.wiki_root / "Sensor.md").exists()


def test_unrelated_page_alias_cannot_be_claimed(paths):
    (paths.wiki_root / "Other.md").write_text('---\naliases: ["Sensor"]\n---\n# Other\n', encoding="utf-8")
    with pytest.raises(ValueError, match="alias"):
        save_topic(paths.wiki_root, topic())


def test_conflicting_sources_block_publication(paths):
    candidate = draft()
    candidate.removed = [{"claim": OLD, "verdict": "conflict", "reason": "notes 1 and 2 disagree"}]
    with pytest.raises(PublishRefused, match="conflicting evidence"):
        publish(paths, topic(), candidate)


def test_bookkeeping_failure_rolls_back_wiki_and_metadata(paths, monkeypatch):
    import agent_context_substrate.wiki_publish as module

    publish(paths, topic(), draft())
    before = {
        path: path.read_bytes()
        for root in (paths.wiki_root, paths.data_dir / "wiki_compile")
        for path in root.rglob("*")
        if path.is_file()
    }
    original = module.write_json

    def fail(path, payload):
        if path.parent.name == "published-sources":
            raise OSError("metadata disk full")
        original(path, payload)

    monkeypatch.setattr(module, "write_json", fail)
    with pytest.raises(OSError, match="disk full"):
        publish(paths, topic(), draft(NEW))
    assert all(path.read_bytes() == data for path, data in before.items())


def test_interrupted_publication_is_recovered(paths, monkeypatch):
    import agent_context_substrate.wiki_publish as module

    original = module.append_log_entry

    def crash(*args):
        raise KeyboardInterrupt("simulated process loss")

    monkeypatch.setattr(module, "append_log_entry", crash)
    with pytest.raises(KeyboardInterrupt):
        publish(paths, topic(), draft())
    assert (paths.wiki_root / "Sensor.md").is_file()
    assert recover_compile_publications(paths) == 1
    assert not (paths.wiki_root / "Sensor.md").exists()
    monkeypatch.setattr(module, "append_log_entry", original)
    publish(paths, topic(), draft())


def test_recovery_preserves_manual_changes_after_interruption(paths, monkeypatch):
    import agent_context_substrate.wiki_publish as module

    monkeypatch.setattr(module, "append_log_entry", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        publish(paths, topic(), draft())
    page = paths.wiki_root / "Sensor.md"
    page.write_text("Human's new text", encoding="utf-8")
    with pytest.raises(PublishRefused, match="recovery conflict"):
        recover_compile_publications(paths)
    assert page.read_text(encoding="utf-8") == "Human's new text"


def test_approved_change_filters_wiki_search_and_expansion(paths):
    from agent_context_substrate.retrieval import search_knowledge, expand_hit
    from agent_context_substrate.search_index import rebuild_search_index

    publish(paths, topic(), draft())
    opts = {"project_root": paths.project_root, "wiki_root": paths.wiki_root}
    handle = next(h.hit_id for h in search_knowledge("threshold", **opts) if h.source_type == "wiki")
    correction(paths)
    rebuild_search_index(paths.project_root, paths.wiki_root)
    for backend in ("lexical", "hybrid"):
        assert not [h for h in search_knowledge("threshold", backend=backend, **opts) if h.source_type == "wiki"]
    with pytest.raises(ValueError, match="withdrawn"):
        expand_hit(handle, **opts)


def test_multiline_alias_collision(paths):
    (paths.wiki_root / "Other.md").write_text(
        "---\naliases:\n  - Sensor\n  - OtherName\n---\n# Other\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="alias"):
        save_topic(paths.wiki_root, topic())


def test_paraphrase_invalidated_by_exact_source_message(paths):
    correction(paths)
    atoms = paths.data_dir / "atoms/claims.jsonl"
    atoms.write_text(
        json.dumps({"atom_id": "a1", "text": OLD, "session_id": "s1", "evidence_message_ids": [5]}) + "\n",
        encoding="utf-8",
    )
    paraphrase = Note(
        1,
        "Previous maximum",
        "first setting",
        "before",
        "2026-12-01",
        "user",
        "s1",
        "durable",
        ["session:s1#message=5"],
    )
    unrelated = Note(
        2, "Separate fact", "independent", "ok", "2026-12-01", "user", "s1", "durable", ["session:s1#message=51"]
    )
    store = TopicEvidence("Sensor", [paraphrase, unrelated])
    reconcile_evidence(paths, store)
    assert [n.fact for n in store.notes] == ["Separate fact", NEW]
