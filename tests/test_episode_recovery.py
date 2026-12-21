import json
from datetime import datetime, timezone

import pytest

from agent_context_substrate import episode_recovery as er
from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.cli import main
from agent_context_substrate.ledger import SessionLedger
from agent_context_substrate.memory_pointers import import_memory
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.recovery import build_recovery_brief
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.session_start import _load_brief


def bundle(*rows):
    return {
        "session": {"id": "test", "source": "codex", "cwd": "/workspace/example"},
        "messages": [{"id": 2 * i + 1, "role": role, "content": text} for i, (role, text) in enumerate(rows)],
    }


def episode(tmp_path, *rows):
    return er.build_episodes(HarnessPaths(project_root=tmp_path), bundle(*rows))


def items(e, kind):
    return [i["text"] for i in e["summary"]["items"] if i["kind"] == kind]


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def seed(root, raw):
    from agent_context_substrate.finalize_artifacts import build_finalize_artifacts, FinalizeArtifactOptions
    from agent_context_substrate.session_bundle import SessionBundle

    paths = HarnessPaths(project_root=root)
    source = paths.exports_dir / "raw/codex/test.json"
    write(source, raw)
    result = build_finalize_artifacts(
        session_bundle=SessionBundle.from_raw_bundle(raw),
        raw_export_path=source,
        paths=paths,
        options=FinalizeArtifactOptions(
            session_id="test", packet_id="test", task_title="Test", macro_context="Example"
        ),
    )
    SessionLedger(paths.index_dir / "session_ledger.json").mark_completed(
        session_id="test",
        pipeline="session_finalize",
        artifact_paths={"raw_export_path": str(source), "packet_json_path": str(result.packet_json_path)},
        issue_count=0,
    )
    return build_recovery_brief("test", project_root=root, wiki_root=root / "wiki", episodes=False)


def test_long_conversation_middle_and_last_correction(tmp_path):
    p = episode(
        tmp_path,
        ("user", "First request"),
        ("assistant", "x" * 26000),
        ("user", "New task: transport"),
        ("assistant", "We chose SQLite because one writer is sufficient."),
        ("user", "New task: limits"),
        ("assistant", "Decision: use 10"),
        ("user", "Correction: use 25"),
        ("assistant", "Implemented the change."),
    )
    assert len(p["episodes"]) == 4
    assert items(p["episodes"][1], "reason") and items(p["episodes"][1], "decision")
    assert p["episodes"][2]["superseded"] and "use 10" not in json.dumps(p)
    assert "use 25" in items(p["episodes"][-1], "decision")[0]
    assert p["episodes"][1]["pointer"] == "codex-thread:test#messages=5,7"


@pytest.mark.parametrize(
    "output,report,state",
    [
        ("2 passed", "Implemented and verified.", "completed"),
        ("2 passed", "I will implement the change.", "active"),
        ("2 passed", "Not fixed yet.", "active"),
        ("2 passed", "Implemented. Deployment pending.", "active"),
        ("1 failed, 2 passed", "Completed.", "blocked"),
        ("function_call name=echo arguments=2 passed", "Completed.", "active"),
        ("exit code 0", "Completed.", "active"),
    ],
)
def test_proposal_report_and_tool_are_distinct(tmp_path, output, report, state):
    p = episode(tmp_path, ("user", "Implement it"), ("tool", output), ("assistant", report))
    assert p["state"] == state
    if state == "completed":
        assert p["state_evidence"] == [3, 5]
    if state == "blocked":
        assert items(p["episodes"][0], "failure")


def test_answered_questions_and_stopped_work(tmp_path):
    p = episode(
        tmp_path,
        ("user", "What did we decide?"),
        ("assistant", "We chose file storage."),
        ("user", "Stop here"),
        ("assistant", "Next: retry later"),
    )
    assert not items(p["episodes"][0], "question")
    assert p["state"] == "blocked"
    assert items(p["episodes"][-1], "next") == ["retry later"]
    assert episode(tmp_path, ("user", "What next?"))["episodes"][0]["summary"]["items"][-1]["kind"] == "question"
    assert episode(tmp_path, ("assistant", "I suggest a retry."))["state"] == "unknown"


def test_unchanged_cache_and_partial_recompute(tmp_path, monkeypatch):
    raw = bundle(("user", "One"), ("assistant", "Decision: use A"), ("user", "Two"), ("assistant", "Decision: use B"))
    paths = HarnessPaths(project_root=tmp_path)
    p = er.build_episodes(paths, raw)
    calls = []
    original = er._extract

    def count(rows, notes):
        calls.append(rows[0]["id"])
        return original(rows, notes)

    monkeypatch.setattr(er, "_extract", count)
    assert er.build_episodes(paths, raw, previous=p) == p and not calls
    raw["messages"][-1]["content"] = "Decision: use C"
    changed = er.build_episodes(paths, raw, previous=p)
    assert calls == [5] and changed["episodes"][0] == p["episodes"][0]
    assert changed["episodes"][1]["id"] == p["episodes"][1]["id"]
    assert changed["input_hash"] != p["input_hash"]


def test_preview_selected_apply_and_stale_review(tmp_path, capsys):
    root = tmp_path / "project"
    brief = seed(root, bundle(("user", "Which option?"), ("tool", "3 passed"), ("assistant", "Done. We chose SQLite.")))
    original = brief.recovery_json_path.read_bytes()
    folder = tmp_path / "review"
    cmd = ["rebuild-recovery-briefs", "--episodes", "--project-root", str(root), "--json"]
    assert main([*cmd, "--dry-run", "--preview-dir", str(folder)]) == 0
    assert json.loads(capsys.readouterr().out)["episode_states"] == {"completed": 1}
    assert brief.recovery_json_path.read_bytes() == original
    with pytest.raises(SystemExit):
        main(cmd)
    apply = [*cmd, "--apply-preview", str(folder), "--session-id", "test"]
    brief.recovery_json_path.write_text("{}", encoding="utf-8")
    assert main(apply) == 1
    assert "preview" in capsys.readouterr().out
    brief.recovery_json_path.write_bytes(original)
    assert main(apply) == 0
    updated = json.loads(brief.recovery_json_path.read_text(encoding="utf-8"))
    assert updated["summary_source"] == "episodes"
    assert not updated["next_actions"] and not updated["open_questions"]
    assert not any(i["code"] == "missing_next_step" for i in updated["quality_gate"]["issues"])


def test_recovery_search_and_withdrawal(tmp_path):
    paths = HarnessPaths(project_root=tmp_path)
    raw = bundle(("user", "Select storage"), ("assistant", "Decision: durable SQLite"), ("user", "New task: docs"))
    seed(tmp_path, raw)
    brief = build_recovery_brief("test", project_root=tmp_path, wiki_root=tmp_path / "wiki", episodes=True)
    kwargs = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    hits = search_knowledge("SQLite", mode="recovery", **kwargs)
    hit = next(h for h in hits if h.provenance[0].startswith("episode:"))
    assert json.loads(expand_hit(hit.hit_id, **kwargs).content)["start"] == 1
    write(tmp_path / "data/atoms/claims.jsonl", {"atom_id": "a", "session_id": "test", "text": "durable SQLite"})
    event, _ = propose_atom_revision(
        paths=paths,
        kind="retract",
        target="a",
        reason="wrong",
        evidence_refs=["codex-thread:test#messages=3"],
        event_time=datetime.now(timezone.utc).isoformat(),
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")
    assert not search_knowledge("SQLite", mode="recovery", **kwargs)
    assert _load_brief(tmp_path, "test", {}) is None
    with pytest.raises(ValueError, match="stale"):
        expand_hit(hit.hit_id, **kwargs)
    new = build_recovery_brief("test", **kwargs, episodes=True)
    assert brief.decisions and not new.decisions


def test_auto_ranges_do_not_duplicate_or_reactivate_superseded_text(tmp_path):
    raw = bundle(
        ("user", "Choose old"),
        ("assistant", "Decision: oldvalue"),
        ("user", "Correction: newvalue"),
        ("assistant", "Implemented."),
        ("user", "New task: readme"),
    )
    raw["session"]["cwd"] = str(tmp_path / "workspace")
    write(tmp_path / "data/exports/raw/codex/test.json", raw)
    spec = {
        "project_id": "p",
        "aliases": [str(tmp_path / "workspace")],
        "tasks": [{"id": "t", "title": "Storage", "episodes": ["a"]}],
        "episodes": [{"id": "a", "source": "codex", "session_id": "test", "auto": True}],
    }
    index = import_memory(tmp_path, spec)
    assert len(index["reverse"]["session:codex:test"]) == 2
    opts = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki", "memory_project": "p"}
    assert not search_knowledge("oldvalue", **opts)
    assert search_knowledge("newvalue", **opts)
    assert import_memory(tmp_path, spec)["revision"] == 1


def test_segmented_backend_only_calls_changed_micro(tmp_path, monkeypatch):
    from agent_context_substrate.summarizer_backends import HeuristicSummarizerBackend
    from agent_context_substrate.summary_pipeline import SummaryOptions, build_v2_summary_artifacts

    monkeypatch.setenv("ACS_EPISODE_MICROS", "1")
    calls = []

    class Backend(HeuristicSummarizerBackend):
        def summarize_micro(self, evidence, **kwargs):
            calls.append(evidence.micro_id)
            return super().summarize_micro(evidence, **kwargs)

        def summarize_unit(self, **kwargs):
            calls.append("unit")
            return super().summarize_unit(**kwargs)

    raw = bundle(
        ("user", "Select storage"),
        ("assistant", "We chose SQLite because transactions matter."),
        ("user", "New task: docs"),
        ("assistant", "Updated the manual."),
    )

    def run():
        return build_v2_summary_artifacts(
            raw_bundle=raw,
            paths=HarnessPaths(project_root=tmp_path),
            options=SummaryOptions(session_id="test", packet_id="test", unit_title="Test", goal="Run"),
            backend_factory=lambda *args: Backend(),
        )

    run()
    assert len(calls) == 3 and calls[0] != calls[1] and calls[2] == "unit"
    run()
    assert len(calls) == 3
    raw["messages"][-1]["content"] = "Updated the guide."
    run()
    assert calls[3:] == [calls[1], "unit"]
    assert len(list((tmp_path / "data/cache/episode_micros").glob("*.json"))) == 3


def test_injection_only_skipped_and_unknown(tmp_path, capsys):
    root = tmp_path / "project"
    old = seed(root, bundle(("user", "Check this."), ("assistant", "Checked.")))
    before = old.recovery_json_path.read_bytes()
    write(root / "data/exports/raw/codex/test.json", bundle(("user", "<environment_context>not a task")))
    assert main(["rebuild-recovery-briefs", "--project-root", str(root), "--dry-run", "--episodes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["skipped_no_messages"] == ["test"]
    assert before == old.recovery_json_path.read_bytes()


def test_unrelated_ledger_events_do_not_disable_other_sessions(tmp_path):
    paths = HarnessPaths(project_root=tmp_path)
    raw = bundle(("user", "Choose storage"), ("assistant", "Decision: durable SQLite"))
    brief = {"session_id": "test", "episode_recovery": er.build_episodes(paths, raw)}
    write(tmp_path / "data/atoms/claims.jsonl", {"atom_id": "other-1", "session_id": "other", "text": "use XML"})
    event, _ = propose_atom_revision(
        paths=paths,
        kind="retract",
        target="other-1",
        reason="wrong",
        evidence_refs=["codex-thread:other#messages=1"],
        event_time=datetime.now(timezone.utc).isoformat(),
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")
    assert not er.outdated(tmp_path, brief)
    assert er.build_episodes(paths, raw, previous=brief["episode_recovery"]) == brief["episode_recovery"]


def test_cross_episode_decision_keeps_all_evidence_without_misassignment(tmp_path):
    from agent_context_substrate.models import EvidenceBackedText, UnitSummaryV2

    raw = bundle(
        ("user", "Choose storage"),
        ("assistant", "SQLite"),
        ("user", "What about rollback?"),
        ("assistant", "Use the log."),
    )
    unit = UnitSummaryV2(
        unit_id="u",
        session_id="test",
        title="t",
        goal="g",
        state="legacy free text",
        decisions=[EvidenceBackedText("SQLite with a log", [3, 7], 0.9), EvidenceBackedText("invented", [999], 1)],
    )
    p = er.build_episodes(HarnessPaths(project_root=tmp_path), raw, unit)
    assert unit.state == "legacy free text"
    assert p["decisions"] == [
        {"text": "SQLite with a log", "message_ids": [3, 7], "episodes": sorted(e["id"] for e in p["episodes"])}
    ]
    assert all("SQLite with a log" not in items(e, "decision") for e in p["episodes"])


def test_cached_long_notes_rejected_if_prefix_changed(tmp_path):
    from agent_context_substrate.long_conversation import _fold, _messages, _pieces, cached_notes
    from agent_context_substrate.llm_runtime import LLMInputSafetyOptions
    from agent_context_substrate.evidence import build_micro_evidence_bundle

    safety = LLMInputSafetyOptions(max_input_chars=1200)
    raw = bundle(*[("user", f"Request {i} " + "x" * 200) for i in range(10)])
    evidence = build_micro_evidence_bundle(raw_bundle=raw, micro_id="m")
    path = tmp_path / "notes.json"
    parts = _pieces(_messages(evidence, safety=safety, max_chars=300), max_chars=600)
    _fold(
        parts[:-1],
        max_chars=300,
        llm=lambda *a: {"notes": [{"kind": "decision", "text": "A", "message_ids": [1]}]},
        path=path,
    )
    assert cached_notes(evidence, path, safety)[0]["text"] == "A"
    raw["messages"][0]["content"] = "Changed"
    changed = build_micro_evidence_bundle(raw_bundle=raw, micro_id="m")
    assert cached_notes(changed, path, safety) == []


def test_stale_hit_cannot_follow_a_changed_episode(tmp_path):
    raw = bundle(("user", "Test storage"), ("assistant", "Decision: durable SQLite"))
    seed(tmp_path, raw)
    opts = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}
    build_recovery_brief("test", **opts, episodes=True)
    hit = next(h for h in search_knowledge("SQLite", mode="recovery", **opts) if h.provenance[0].startswith("episode:"))
    raw["messages"][-1]["content"] = "Decision: durable JSON"
    write(tmp_path / "data/exports/raw/codex/test.json", raw)
    build_recovery_brief("test", **opts, episodes=True)
    with pytest.raises(ValueError, match="no longer current"):
        expand_hit(hit.hit_id, **opts)
