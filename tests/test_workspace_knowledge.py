"""Exact recorded directories restrict knowledge results to replayable turn extracts."""

import gzip
import json

import pytest

from agent_context_substrate.ledger import SessionLedger
from agent_context_substrate import retrieval
from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.cli import main
from agent_context_substrate.models import ContextPacket
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.retrieval_ids import decode_hit_id
from agent_context_substrate.search_index import fts5_trigram_available, rebuild_search_index
from agent_context_substrate.session_bundle import SessionBundle
from agent_context_substrate.turn_summaries import summarize_turns


FIRST = "C:/private-one/Zephyr"
SECOND = "C:/private-two/Zephyr"
QUESTION = "What is the relay failover status?"
EARLIER = "Relay failover is still unverified."
LATER = "Relay failover succeeded."


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")


def record(root, sid, cwd, answer=EARLIER):
    content = {
        "session": {"id": sid, "source": "codex", "cwd": cwd},
        "messages": [
            {"id": 5, "timestamp": "2026-04-02T12:00:01Z", "role": "user", "content": "Verify relay failover."},
            {"id": 9, "timestamp": "2026-04-02T12:00:02Z", "role": "assistant", "content": answer},
        ],
    }
    raw = root / "data/exports/raw/codex" / f"{sid}.json"
    packet = root / "data/exports/context_packets" / f"{sid}.json"
    write(raw, content)
    turns = summarize_turns(SessionBundle.from_raw_bundle(content), sid)
    write(packet, ContextPacket(sid, "Relay failover aggregate", "unscoped", turn_summaries=turns).to_dict())
    SessionLedger(root / "data/index/session_ledger.json").mark_completed(
        session_id=sid, pipeline="session_finalize",
        artifact_paths={"raw_export_path": str(raw), "packet_json_path": str(packet)}, issue_count=0,
    )
    return raw, packet


@pytest.fixture
def store(tmp_path):
    return {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}


@pytest.mark.parametrize("backend", ["lexical", "hybrid", "auto"])
def test_exact_workspace_omits_other_checkouts_unbound_sources_and_aggregates(tmp_path, store, backend):
    record(tmp_path, "one", r"\\?\C:\private-one\Zephyr")
    record(tmp_path, "two", SECOND, LATER)
    record(tmp_path, "child", FIRST + "/src", LATER)
    record(tmp_path, "unknown", None, LATER)
    store["wiki_root"].mkdir()
    (store["wiki_root"] / "relay.md").write_text("# Relay failover\nUnscoped relay failover", encoding="utf-8")
    write(tmp_path / "data/atoms/claims.jsonl", {"atom_id": "other", "text": "Relay failover succeeded in the lab."})
    if backend != "lexical" and fts5_trigram_available():
        rebuild_search_index(**store)
    assert len(search_knowledge(QUESTION, backend=backend, limit=30, **store)) > 1
    [one] = search_knowledge(QUESTION, backend=backend, workspace=FIRST.lower(), **store)
    assert one.source_type == "micro_summary" and one.snippet == EARLIER
    assert "private" not in json.dumps([one.to_dict(), decode_hit_id(one.hit_id)])
    assert EARLIER in expand_hit(one.hit_id, workspace=FIRST, **store).content
    for missing in (None, SECOND, FIRST + "/src"):
        with pytest.raises(ValueError, match="workspace"):
            expand_hit(one.hit_id, workspace=missing, **store)
    assert not search_knowledge(QUESTION, workspace="C:/private-one", **store)
    assert not search_knowledge(QUESTION, workspace="/different/Zephyr", include_history=True, **store)
    [two] = search_knowledge(QUESTION, backend=backend, workspace=SECOND, **store)
    assert two.snippet == LATER


@pytest.mark.parametrize("change", ["session", "directory", "missing", "body", "packet", "mixed", "retired"])
def test_recheck_workspace_at_search_and_open_after_archiving(tmp_path, store, change):
    raw, packet = record(tmp_path, "one", "/opt/Current/Zephyr")
    archived = raw.with_suffix(".json.gz")
    original = raw.read_bytes()
    archived.write_bytes(gzip.compress(original))
    raw.unlink()
    options = {**store, "workspace": "/opt/Current/Zephyr"}
    [hit] = search_knowledge(QUESTION, **options)
    assert "[9]" in expand_hit(hit.hit_id, **options).content
    assert not search_knowledge(QUESTION, workspace="/opt/current/Zephyr", **store)
    data = json.loads(original)
    if change == "missing":
        archived.unlink()
    elif change == "retired":
        write(tmp_path / "data/index/session_ledger.json", {})
    elif change in {"packet", "mixed"}:
        contents = json.loads(packet.read_bytes())
        turn = contents["turn_summaries"][0]
        if change == "packet":
            turn["summary"] = "[9] " + LATER
        else:
            contents["turn_summaries"].append({**turn, "session_id": "two", "micro_id": "two-turn-5"})
        write(packet, contents)
    else:
        if change == "session":
            data["session"]["id"] = "two"
        elif change == "directory":
            data["session"]["cwd"] = "/opt/other/Zephyr"
        else:
            data["messages"][1]["content"] = LATER
        write(raw, data)
    for historical in (False, True):
        assert not search_knowledge(QUESTION, include_history=historical, **options)
        with pytest.raises(ValueError, match="workspace|evidence changed"):
            expand_hit(hit.hit_id, include_history=historical, **options)


def test_changed_during_scoped_ranking_cannot_return_the_previous_snapshot(tmp_path, store, monkeypatch):
    raw, _ = record(tmp_path, "one", FIRST)
    rank = retrieval.rank_knowledge_hits

    def change_owner(*args, **kwargs):
        hits = rank(*args, **kwargs)
        assert hits
        current = json.loads(raw.read_bytes())
        current["session"]["cwd"] = SECOND
        write(raw, current)
        return hits

    monkeypatch.setattr(retrieval, "rank_knowledge_hits", change_owner)
    assert not search_knowledge(QUESTION, workspace=FIRST, **store)


def test_workspace_history_does_not_bypass_source_checks(tmp_path, store):
    record(tmp_path, "one", FIRST)
    write(tmp_path / "data/atoms/claims.jsonl", {
        "atom_id": "claim-one", "session_id": "one", "text": EARLIER,
        "source_refs": ["codex-thread:one#messages=9"], "evidence_message_ids": [9],
    })
    [hit] = search_knowledge(QUESTION, workspace=FIRST, **store)
    paths = HarnessPaths(project_root=tmp_path, home_dir=tmp_path / "home")
    event, _ = propose_atom_revision(
        paths=paths, kind="retract", target="claim-one", reason="Incorrect report",
        evidence_refs=["codex-thread:review#messages=12"], event_time="2026-04-03T12:00:00Z",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")
    assert not search_knowledge(QUESTION, workspace=FIRST, **store)
    with pytest.raises(ValueError, match="withdrawn"):
        expand_hit(hit.hit_id, workspace=FIRST, **store)
    [historical] = search_knowledge(QUESTION, workspace=FIRST, include_history=True, **store)
    assert EARLIER in expand_hit(historical.hit_id, workspace=FIRST, include_history=True, **store).content
    with pytest.raises(ValueError, match="workspace"):
        expand_hit(historical.hit_id, workspace=SECOND, include_history=True, **store)


def test_workspace_knowledge_cli_returns_only_the_approved_turn(tmp_path, capsys):
    record(tmp_path, "one", FIRST)
    record(tmp_path, "two", SECOND, LATER)
    args = ["--project-root", str(tmp_path), "--workspace", FIRST, "--json"]
    assert main(["search-knowledge", "--query", QUESTION, *args]) == 0
    [hit] = json.loads(capsys.readouterr().out)
    assert hit["snippet"] == EARLIER
    assert main(["expand-hit", "--hit-id", hit["hit_id"], *args]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["metadata"]["evidence_message_ids"] == [5, 9]
    assert detail["content"] == "[9] " + EARLIER
    with pytest.raises(SystemExit, match="workspace"):
        main(["expand-hit", "--hit-id", hit["hit_id"], "--project-root", str(tmp_path)])


@pytest.mark.parametrize("bad", [".", "", "/", "C:/", "../project", "/src/../project", "C:incomplete"])
def test_invalid_directory_cannot_fall_back_to_global_search(store, bad):
    with pytest.raises(ValueError, match="workspace"):
        search_knowledge(QUESTION, workspace=bad, **store)


@pytest.mark.parametrize("bad", [{"memory_project": "one"}, {"mode": "graph"}, {"mode": "recovery"}, {"include_raw": True}])
def test_reject_incompatible_search_modes(store, bad):
    with pytest.raises(ValueError, match="workspace"):
        search_knowledge(QUESTION, workspace=FIRST, **bad, **store)
