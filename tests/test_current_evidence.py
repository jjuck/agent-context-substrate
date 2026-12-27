"""Retire one source across retrieval, opening saved results and starting a session."""

from datetime import datetime, timezone
import json

import pytest

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.cli import main
from agent_context_substrate.conversation_index import open_passage
from agent_context_substrate.episode_recovery import ledger_stamp
from agent_context_substrate.models import ContextPacket, MicroSummary, RawSessionReference
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.retrieval_ids import decode_hit_id
from agent_context_substrate.search_index import fts5_trigram_available, rebuild_search_index
from agent_context_substrate.session_bundle import SessionBundle, SessionMessage
from agent_context_substrate.session_start import build_session_start_output
from agent_context_substrate.turn_summaries import summarize_turns
from agent_context_substrate.wiki_evidence import page_id


BEFORE = "2026-04-01T07:00:00Z"
NOW = datetime(2026, 4, 1, 9, tzinfo=timezone.utc)
OLD = "Export to ivorybucket."
VALID = "Salmon monitor is running."


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return str(path)


@pytest.fixture
def corpus(tmp_path):
    paths = HarnessPaths(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    paths.ensure_project_dirs()
    raw = write(paths.exports_dir / "raw/codex/recording.json", {
        "session": {"id": "recording", "title": OLD, "source": "codex", "cwd": str(tmp_path)},
        "messages": [
            {"id": 3, "role": "user", "content": "Choose the export target."},
            {"id": 8, "role": "tool", "content": "Not a passage."},
            {"id": 31, "role": "assistant", "content": OLD + "\n" + "f" * 1199 + "\nLegacy address oldhost."},
            {"id": 35, "role": "user", "content": "Check health."},
            {"id": 49, "role": "assistant", "content": VALID},
        ],
    })

    def summary(name, ids, body):
        ptr = RawSessionReference("recording", ids, "codex", BEFORE, BEFORE, None)
        return MicroSummary(name, "recording", ids, body, "", provenance=ptr)

    first = summary("old", [3, 8, 31], OLD)
    second = summary("live", [35, 49], VALID)
    packet = ContextPacket("recording", "System health", OLD, raw_pointers=[first.provenance, second.provenance],
                           micro_summaries=[first], turn_summaries=[first, second])
    write(paths.exports_dir / "context_packets/recording.json", packet.to_dict())
    brief = write(paths.exports_dir / "recovery/recording.json", {
        "session_id": "recording", "task_title": "System health", "decisions": [OLD], "progress": [VALID],
    })
    write(paths.index_dir / "session_ledger.json", {"session_finalize": {"recording": {
        "session_id": "recording", "updated_at": BEFORE, "status": "completed",
        "artifact_paths": {"raw_export_path": raw, "recovery_json_path": brief},
    }}})
    write(paths.data_dir / "atoms/claims.jsonl", {
        "atom_id": "destination", "text": OLD, "type": "design_claim", "session_id": "recording",
        "evidence_message_ids": [31], "source_refs": [first.provenance.source_ref()],
    })
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target="destination", new_text="Export to pinebucket.",
        evidence_refs=["codex-thread:correction#messages=31"], event_time=NOW.isoformat(),
        reason="Operator confirmed a new target", now=NOW,
    )
    roots = {"project_root": tmp_path, "wiki_root": paths.wiki_root}

    def approve():
        review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=NOW)
        assert ledger_stamp(paths, "correction") == "none"

    return roots, approve


@pytest.mark.parametrize("mode,backend", [
    ("knowledge", "lexical"), ("knowledge", "hybrid"), ("recovery", "auto"), ("conversation", "auto"),
])
def test_approval_invalidates_hits_but_keeps_history_and_disjoint_turns(corpus, mode, backend):
    roots, approve = corpus
    if mode == "conversation" or backend == "hybrid":
        if not fts5_trigram_available():
            pytest.skip("requires FTS5 trigram")
    if backend == "hybrid":
        rebuild_search_index(**roots)

    def search(query="ivorybucket", **options):
        return search_knowledge(query, mode=mode, backend=backend, **roots, **options)

    before = search()
    assert before and all(OLD in expand_hit(hit.hit_id, **roots).content for hit in before)
    approve()
    assert not search()
    assert search(include_history=True)
    assert search(as_of=BEFORE)
    for hit in before:
        with pytest.raises(ValueError, match="withdrawn|stale|corrected"):
            expand_hit(hit.hit_id, **roots)
        assert OLD in expand_hit(hit.hit_id, **roots, include_history=True).content
    if mode != "recovery":  # The legacy brief is one inseparable aggregate.
        hits = search("Salmon monitor")
        assert hits
        for hit in hits:
            assert OLD not in hit.title + hit.snippet + expand_hit(hit.hit_id, **roots).content
    if mode == "conversation":
        assert not search("oldhost")  # also retire other chunks of source message 31


def test_unrelated_saved_passage_drops_partial_title_after_approval(corpus):
    if not fts5_trigram_available():
        pytest.skip("requires FTS5 trigram")
    roots, approve = corpus
    path = roots["project_root"] / "data/exports/raw/codex/recording.json"
    raw = json.loads(path.read_bytes())
    raw["session"]["title"] = "ivorybucket"
    write(path, raw)
    saved = next(hit for hit in search_knowledge("Salmon monitor", mode="conversation", **roots)
                 if VALID in hit.snippet)
    assert saved.title == "ivorybucket"
    approve()
    current = expand_hit(saved.hit_id, **roots)
    assert VALID in current.content and current.hit.title == "recording"
    assert "ivorybucket" not in json.dumps(current.to_dict())
    assert "ivorybucket" not in json.dumps(decode_hit_id(current.hit.hit_id))
    assert expand_hit(current.hit.hit_id, **roots) == current


def test_open_checks_neighbors_and_requires_explicit_history(corpus, capsys):
    if not fts5_trigram_available():
        pytest.skip("requires FTS5 trigram")
    roots, approve = corpus
    root = roots["project_root"]
    assert search_knowledge("oldhost", mode="conversation", **roots)
    assert "oldhost" in open_passage("recording#5", project_root=root)
    approve()
    current = open_passage("recording#5", project_root=root)
    assert VALID in current and "oldhost" not in current and OLD not in current
    args = ["recall", "--project-root", str(root), "--open", "recording#1"]
    assert main(args) == 2
    assert OLD not in capsys.readouterr().out
    assert main([*args, "--include-history"]) == 0
    assert OLD in capsys.readouterr().out


@pytest.mark.parametrize("suffix", [
    pytest.param("", id="complete"),
    pytest.param("\n" + "w" * 1250 + "\n" + OLD, id="mixed"),
    pytest.param("\n" + "w" * 2400 + " " + OLD, id="omitted-from-short-extract"),
])
def test_reused_evidence_requires_the_complete_approved_message_for_both_routes(tmp_path, suffix):
    roots = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    paths = HarnessPaths(**roots)
    paths.ensure_project_dirs()
    approved = "Pinehammer is enabled."
    session = SessionBundle("recording", [
        SessionMessage(3, "user", "How is the output configured?"),
        SessionMessage(31, "assistant", approved + suffix),
    ], source="codex", title="Current policy")
    raw = write(paths.exports_dir / "raw/codex/recording.json", session.to_raw_bundle())
    packet = ContextPacket("recording", "Current policy", "", turn_summaries=summarize_turns(session, "recording"))
    write(paths.exports_dir / "context_packets/recording.json", packet.to_dict())
    write(paths.index_dir / "session_ledger.json", {"session_finalize": {"recording": {
        "session_id": "recording", "updated_at": BEFORE, "status": "completed", "artifact_paths": {"raw_export_path": raw},
    }}})
    write(paths.data_dir / "atoms/claims.jsonl", {
        "atom_id": "destination", "text": OLD, "session_id": "recording", "evidence_message_ids": [31],
    })
    modes = ["knowledge", "conversation"] if fts5_trigram_available() else ["knowledge"]
    saved = {mode: search_knowledge("Pinehammer", mode=mode, **roots) for mode in modes}
    assert all(saved.values())
    event, _ = propose_atom_revision(
        paths=paths, kind="revise", target="destination", new_text=approved,
        evidence_refs=["codex-thread:recording#messages=31"], event_time=NOW.isoformat(),
        reason="Verified the complete statement", now=NOW,
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved", now=NOW)
    for mode in modes:
        hits = search_knowledge("Pinehammer", mode=mode, **roots)
        if suffix:
            assert not hits
            with pytest.raises(ValueError):
                expand_hit(saved[mode][0].hit_id, **roots)
            assert search_knowledge("Pinehammer", mode=mode, include_history=True, **roots)
        else:
            assert hits and approved in hits[0].snippet
            assert approved in expand_hit(hits[0].hit_id, **roots).content


def test_copied_attribution_split_across_messages_is_hidden_from_search_and_open(corpus):
    if not fts5_trigram_available():
        pytest.skip("requires FTS5 trigram")
    roots, approve = corpus
    path = roots["project_root"] / "data/exports/raw/codex/recording.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["messages"].extend([
        {"id": 52, "role": "user", "content": "Recalled policy: Export to"},
        {"id": 59, "role": "assistant", "content": "ivorybucket."},
    ])
    write(path, raw)
    before = search_knowledge("ivorybucket", mode="conversation", **roots)
    assert any(hit.snippet.endswith("] ivorybucket.") for hit in before)
    approve()
    assert not search_knowledge("ivorybucket", mode="conversation", **roots)
    for hit in before:
        with pytest.raises(ValueError):
            expand_hit(hit.hit_id, **roots)
        assert "ivorybucket." in expand_hit(hit.hit_id, include_history=True, **roots).content
    assert "ivorybucket." not in open_passage("recording#5", project_root=roots["project_root"])


def test_session_start_rechecks_a_legacy_brief_after_approval(corpus):
    roots, approve = corpus
    root = str(roots["project_root"])

    def start():
        return build_session_start_output(
            payload={"session_id": "later", "cwd": root},
            config={"project_root": root, "session_start_search_hint": False}, env={}, now=NOW,
        )[0]

    assert OLD in start()["hookSpecificOutput"]["additionalContext"]
    approve()
    assert not start()


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_paraphrased_wiki_honors_source_at_review_and_history_when_atom_id_is_reused(corpus, backend):
    roots, approve = corpus
    if backend == "hybrid" and not fts5_trigram_available():
        pytest.skip("requires FTS5 trigram")
    page = roots["wiki_root"] / "concepts" / "routing.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("# Routing\n\nIvorybucket remains the destination for all exports.", encoding="utf-8")
    data = roots["project_root"] / "data"
    lineage = data / "wiki_compile" / "published-sources" / f"{page_id(page.stem)}.json"
    write(lineage, {"claim_sources": [{"section": "Routing", "refs": ["session:recording#message=31"]}]})

    def pages(**options):
        return [hit for hit in search_knowledge("ivorybucket", backend=backend, **roots, **options)
                if hit.source_type == "wiki"]

    if backend == "hybrid":
        rebuild_search_index(**roots)
    saved, = pages()
    approve()
    assert not pages()
    assert pages(as_of=BEFORE)
    write(data / "atoms/claims.jsonl", {
        "atom_id": "destination", "text": VALID, "session_id": "recording", "evidence_message_ids": [49],
    })
    if backend == "hybrid":
        rebuild_search_index(**roots)
    assert not pages()
    with pytest.raises(ValueError, match="stale|withdrawn|corrected"):
        expand_hit(saved.hit_id, **roots)
    assert pages(as_of=BEFORE) and pages(include_history=True)
    assert "Ivorybucket" in expand_hit(saved.hit_id, include_history=True, **roots).content

    # A new page with an unrelated raw reference must survive the old review.
    write(lineage, {"claim_sources": [{"section": "Routing", "refs": ["session:recording#message=49"]}]})
    assert pages()


def test_republished_wiki_reloads_the_current_heading_and_reference(corpus):
    roots, approve = corpus
    page = roots["wiki_root"] / "concepts/routing.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    lineage = roots["project_root"] / "data/wiki_compile/published-sources" / f"{page_id(page.stem)}.json"
    page.write_text(f"# {OLD}\n", encoding="utf-8")
    write(lineage, {"claim_sources": [{"section": "Routing", "refs": ["session:recording#message=31"]}]})
    saved = next(h for h in search_knowledge("ivorybucket", **roots) if h.source_type == "wiki")
    assert saved.title == OLD
    approve()
    with pytest.raises(ValueError, match="withdrawn"):
        expand_hit(saved.hit_id, **roots)
    page.write_text(f"# Monitor\n{VALID}\n", encoding="utf-8")
    write(lineage, {"claim_sources": [{"section": "Monitor", "refs": ["session:recording#message=49"]}]})
    current = expand_hit(saved.hit_id, **roots)
    assert current.hit.title == "Monitor" and VALID in current.content
    assert OLD not in json.dumps(current.to_dict())
    assert OLD not in json.dumps(decode_hit_id(current.hit.hit_id))
    assert expand_hit(current.hit.hit_id, **roots) == current
