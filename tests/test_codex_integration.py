from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import agent_context_substrate.codex_integration as codex_integration
import pytest
from agent_context_substrate.codex_integration import (
    CodexConfigChangedError,
    CodexThreadChangedError,
    CodexWatcherState,
    discover_due_codex_threads,
    run_codex_thread_finalize_pipeline,
)
from agent_context_substrate.codex_runtime_config import codex_config_digest
from agent_context_substrate.codex_source import CodexWorkspaceMismatch
from agent_context_substrate.promotions import PromotionCandidate
from agent_context_substrate.retrieval import search_knowledge


def _write_codex_thread(codex_home: Path, *, thread_id: str, rollout_path: Path) -> None:
    rollout_path.parent.mkdir(parents=True, exist_ok=True)
    rollout_path.write_text(
        "\n".join(
            [
                json.dumps({"timestamp": "2026-06-01T00:00:00Z", "payload": {"type": "user_message", "message": "Build Codex support"}}),
                json.dumps({"timestamp": "2026-06-01T00:01:00Z", "payload": {"type": "agent_message", "message": "Codex support is implemented"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with sqlite3.connect(codex_home / "state_5.sqlite") as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at TEXT, cwd TEXT, title TEXT, archived INTEGER)"
        )
        connection.execute(
            "INSERT OR REPLACE INTO threads (id, rollout_path, updated_at, cwd, title, archived) VALUES (?, ?, ?, ?, ?, 0)",
            (thread_id, str(rollout_path), "2026-06-01T00:01:00Z", str(codex_home / "project"), "Codex support"),
        )


def test_codex_finalize_exports_packet_recovery_and_ledger(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home.mkdir()
    wiki_root.mkdir()
    _write_codex_thread(
        codex_home,
        thread_id="thread-1",
        rollout_path=codex_home / "sessions" / "rollout-thread-1.jsonl",
    )

    result = run_codex_thread_finalize_pipeline(
        thread_id="thread-1",
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
    )

    assert result.session_id == "thread-1"
    assert result.raw_export_path.exists()
    assert result.packet_json_path.exists()
    assert result.packet_markdown_path.exists()
    assert result.recovery_json_path.exists()
    assert (project_root / "data" / "index" / "session_ledger.json").exists()
    packet_payload = json.loads(result.packet_json_path.read_text(encoding="utf-8"))
    assert packet_payload["raw_pointers"][0]["source"] == "codex"
    assert packet_payload["micro_summaries"][0]["provenance"]["source"] == "codex"
    assert packet_payload["unit_summaries"][0]["provenance"]["source"] == "codex"
    recovery_payload = json.loads(result.recovery_json_path.read_text(encoding="utf-8"))
    assert recovery_payload["provenance"] == ["codex-thread:thread-1#messages=1,2"]
    hits = search_knowledge("Codex support", project_root=project_root, wiki_root=wiki_root, mode="knowledge")
    codex_hits = [hit for hit in hits if hit.source_path == "data/exports/context_packets/thread-1.json"]
    assert codex_hits
    assert all("codex-thread:thread-1#messages=1,2" in hit.provenance for hit in codex_hits)


def test_codex_finalize_auto_summary_falls_back_and_records_ledger_metadata(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    missing_codex = tmp_path / "missing-codex.exe"
    codex_home.mkdir()
    wiki_root.mkdir()
    _write_codex_thread(
        codex_home,
        thread_id="thread-auto",
        rollout_path=codex_home / "sessions" / "rollout-thread-auto.jsonl",
    )

    result = run_codex_thread_finalize_pipeline(
        thread_id="thread-auto",
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        summary_mode="auto",
        codex_cli_command=missing_codex,
        summary_cache=True,
    )

    assert result.summary_micro_path is not None
    assert result.summary_unit_path is not None
    micro_payload = json.loads(result.summary_micro_path.read_text(encoding="utf-8"))
    unit_payload = json.loads(result.summary_unit_path.read_text(encoding="utf-8"))
    assert micro_payload["metadata"]["mode"] == "heuristic"
    assert micro_payload["metadata"]["fallback_from"] == "auto"
    assert micro_payload["metadata"]["fallback_reason"] == "codex_cli_unavailable"
    assert unit_payload["metadata"]["fallback_from"] == "auto"

    ledger_payload = json.loads((project_root / "data" / "index" / "session_ledger.json").read_text(encoding="utf-8"))
    record = ledger_payload["session_finalize"]["thread-auto"]
    assert record["artifact_paths"]["summary_mode"] == "auto"
    assert record["artifact_paths"]["summary_micro_mode"] == "heuristic"
    assert record["artifact_paths"]["summary_micro_fallback_from"] == "auto"
    assert record["artifact_paths"]["summary_micro_fallback_reason"] == "codex_cli_unavailable"


def test_codex_finalize_auto_applies_flexible_wiki_patch_when_judge_approves(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home.mkdir()
    wiki_root.mkdir()
    _write_codex_thread(
        codex_home,
        thread_id="thread-wiki",
        rollout_path=codex_home / "sessions" / "rollout-thread-wiki.jsonl",
    )
    requests: list[dict[str, object]] = []

    def judge_router(request: dict[str, object]) -> dict[str, object]:
        requests.append(request)
        return {
            "ok": True,
            "score": 0.93,
            "decision": "apply_flexible",
            "candidate_ids": [request["candidates"][0]["candidate_id"]],
            "issues": [],
            "rationale": "The thread contains durable implementation knowledge for the LLM Wiki.",
            "metadata": {"model": "judge-test"},
        }

    result = run_codex_thread_finalize_pipeline(
        thread_id="thread-wiki",
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        summary_mode="heuristic",
        wiki_auto_mode="apply-flexible",
        wiki_write_judge_mode="hybrid",
        wiki_write_judge_router=judge_router,
    )

    assert result.wiki_decision_path is not None
    assert result.wiki_patch_path is not None
    assert result.wiki_apply_result is not None
    assert result.wiki_apply_result.applied_patch_ids
    assert requests[0]["kind"] == "wiki-write-judge"
    assert list(wiki_root.rglob("*.md"))
    ledger_payload = json.loads((project_root / "data" / "index" / "session_ledger.json").read_text(encoding="utf-8"))
    record = ledger_payload["session_finalize"]["thread-wiki"]
    assert record["artifact_paths"]["wiki_auto_mode"] == "apply-flexible"
    assert record["artifact_paths"]["wiki_write_decision"] == "apply_flexible"


def test_codex_finalize_auto_merges_same_target_candidates_and_lints_clean(
    tmp_path: Path,
    monkeypatch,
) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home.mkdir()
    wiki_root.mkdir()
    _write_codex_thread(
        codex_home,
        thread_id="thread-wiki-merged",
        rollout_path=codex_home / "sessions" / "rollout-thread-wiki-merged.jsonl",
    )
    candidates = [
        PromotionCandidate(
            candidate_id="thread-wiki-merged-candidate-1",
            packet_id="thread-wiki-merged",
            kind="wiki_update",
            target_page="Agent Context Substrate",
            reason="Watcher behavior is durable.",
            evidence=["claim:thread-wiki-merged-claim-1"],
            proposed_change="run_codex_watch_once discovers due Codex threads and finalizes them.",
            proposed_action="update_existing",
            confidence=0.91,
            status="pending",
            category="codex-runtime-insight",
            page_type="runtime-note",
        ),
        PromotionCandidate(
            candidate_id="thread-wiki-merged-candidate-2",
            packet_id="thread-wiki-merged",
            kind="wiki_update",
            target_page="Agent Context Substrate",
            reason="Flexible write behavior is durable.",
            evidence=["claim:thread-wiki-merged-claim-2"],
            proposed_change="Approved flexible wiki writes should produce lint-clean durable pages.",
            proposed_action="update_existing",
            confidence=0.92,
            status="pending",
            category="codex-runtime-insight",
            page_type="runtime-note",
        ),
    ]

    def export_candidates(*, packet_id: str, paths):
        promotion_dir = paths.project_root / "data" / "promotions"
        promotion_dir.mkdir(parents=True, exist_ok=True)
        json_path = promotion_dir / f"{packet_id}.json"
        markdown_path = promotion_dir / f"{packet_id}.md"
        json_path.write_text(
            json.dumps([candidate.to_dict() for candidate in candidates], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        markdown_path.write_text("# Promotion Candidates\n", encoding="utf-8")
        return json_path, markdown_path

    monkeypatch.setattr(codex_integration, "export_promotion_candidates", export_candidates)

    def judge_router(request: dict[str, object]) -> dict[str, object]:
        return {
            "ok": True,
            "score": 0.94,
            "decision": "apply_flexible",
            "candidate_ids": [candidate["candidate_id"] for candidate in request["candidates"]],
            "issues": [],
            "rationale": "Both candidates describe durable ACS behavior.",
            "metadata": {"model": "judge-test"},
        }

    result = run_codex_thread_finalize_pipeline(
        thread_id="thread-wiki-merged",
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        summary_mode="heuristic",
        wiki_auto_mode="apply-flexible",
        wiki_write_judge_mode="hybrid",
        wiki_write_judge_router=judge_router,
    )

    assert result.wiki_apply_result is not None
    assert result.wiki_apply_result.dry_run is False
    assert result.wiki_apply_result.applied_patch_ids == ["thread-wiki-merged-patch-1"]
    assert result.lint_issue_count == 0
    page_text = (wiki_root / "Agent Context Substrate.md").read_text(encoding="utf-8")
    assert "run_codex_watch_once discovers due Codex threads and finalizes them." in page_text
    assert "Approved flexible wiki writes should produce lint-clean durable pages." in page_text
    assert "category: codex-runtime-insight" in page_text
    assert "[[Agent Context Substrate]]" in (wiki_root / "index.md").read_text(encoding="utf-8")
    promotion_payload = json.loads((project_root / "data" / "promotions" / "thread-wiki-merged.json").read_text(encoding="utf-8"))
    assert [candidate["status"] for candidate in promotion_payload] == ["applied", "applied"]


def test_codex_finalize_applies_only_candidates_selected_by_judge(tmp_path: Path, monkeypatch) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home.mkdir()
    wiki_root.mkdir()
    _write_codex_thread(
        codex_home,
        thread_id="thread-wiki-subset",
        rollout_path=codex_home / "sessions" / "rollout-thread-wiki-subset.jsonl",
    )
    candidates = [
        PromotionCandidate(
            candidate_id=f"thread-wiki-subset-candidate-{index}",
            packet_id="thread-wiki-subset",
            kind="wiki_update",
            target_page="Agent Context Substrate",
            reason="Durable candidate.",
            evidence=[f"claim:thread-wiki-subset-claim-{index}"],
            proposed_change=change,
            proposed_action="update_existing",
            confidence=0.92,
            status="pending",
        )
        for index, change in enumerate(
            ["Selected durable knowledge.", "Transient knowledge that the judge excluded."],
            start=1,
        )
    ]

    def export_candidates(*, packet_id: str, paths):
        promotion_dir = paths.project_root / "data" / "promotions"
        promotion_dir.mkdir(parents=True, exist_ok=True)
        json_path = promotion_dir / f"{packet_id}.json"
        markdown_path = promotion_dir / f"{packet_id}.md"
        json_path.write_text(json.dumps([candidate.to_dict() for candidate in candidates]), encoding="utf-8")
        markdown_path.write_text("# Promotion Candidates\n", encoding="utf-8")
        return json_path, markdown_path

    monkeypatch.setattr(codex_integration, "export_promotion_candidates", export_candidates)

    def judge_router(_request: dict[str, object]) -> dict[str, object]:
        return {
            "ok": True,
            "score": 0.94,
            "decision": "apply_flexible",
            "candidate_ids": [candidates[0].candidate_id],
            "issues": [],
            "rationale": "Only the first candidate is durable.",
            "metadata": {},
        }

    result = run_codex_thread_finalize_pipeline(
        thread_id="thread-wiki-subset",
        codex_home=codex_home,
        project_root=project_root,
        wiki_root=wiki_root,
        summary_mode="heuristic",
        wiki_auto_mode="apply-flexible",
        wiki_write_judge_mode="hybrid",
        wiki_write_judge_router=judge_router,
    )

    assert result.wiki_apply_result is not None
    assert result.wiki_apply_result.dry_run is False
    page_text = (wiki_root / "Agent Context Substrate.md").read_text(encoding="utf-8")
    assert "Selected durable knowledge." in page_text
    assert "Transient knowledge that the judge excluded." not in page_text
    promotion_payload = json.loads((project_root / "data" / "promotions" / "thread-wiki-subset.json").read_text(encoding="utf-8"))
    assert [candidate["status"] for candidate in promotion_payload] == ["applied", "pending"]


def test_codex_finalize_blocks_wiki_apply_when_rollout_changes_during_judging(tmp_path: Path, monkeypatch) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    codex_home.mkdir()
    wiki_root.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-thread-stale.jsonl"
    _write_codex_thread(codex_home, thread_id="thread-stale", rollout_path=rollout_path)
    expected_fingerprint = next(
        thread.fingerprint
        for thread in codex_integration.discover_codex_threads(codex_home=codex_home, include_archived=True)
        if thread.thread_id == "thread-stale"
    )
    candidate = PromotionCandidate(
        candidate_id="thread-stale-candidate-1",
        packet_id="thread-stale",
        kind="wiki_update",
        target_page="Stale Guard",
        reason="This would be durable if the source snapshot were still current.",
        evidence=["claim:thread-stale-claim-1"],
        proposed_change="Never apply knowledge from a stale rollout snapshot.",
        proposed_action="update_existing",
        confidence=0.95,
        status="pending",
    )

    def export_candidates(*, packet_id: str, paths):
        promotion_dir = paths.project_root / "data" / "promotions"
        promotion_dir.mkdir(parents=True, exist_ok=True)
        json_path = promotion_dir / f"{packet_id}.json"
        markdown_path = promotion_dir / f"{packet_id}.md"
        json_path.write_text(json.dumps([candidate.to_dict()]), encoding="utf-8")
        markdown_path.write_text("# Promotion Candidates\n", encoding="utf-8")
        return json_path, markdown_path

    monkeypatch.setattr(codex_integration, "export_promotion_candidates", export_candidates)

    def judge_router(_request: dict[str, object]) -> dict[str, object]:
        rollout_path.write_text(rollout_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return {
            "ok": True,
            "score": 0.95,
            "decision": "apply_flexible",
            "candidate_ids": [candidate.candidate_id],
            "issues": [],
            "rationale": "The candidate is durable.",
            "metadata": {},
        }

    with pytest.raises(CodexThreadChangedError):
        run_codex_thread_finalize_pipeline(
            thread_id="thread-stale",
            codex_home=codex_home,
            project_root=project_root,
            wiki_root=wiki_root,
            summary_mode="heuristic",
            wiki_auto_mode="apply-flexible",
            wiki_write_judge_mode="hybrid",
            wiki_write_judge_router=judge_router,
            expected_rollout_fingerprint=expected_fingerprint,
        )

    assert not (wiki_root / "Stale Guard.md").exists()


def test_codex_finalize_stops_when_canonical_config_changes_during_summary(tmp_path: Path, monkeypatch) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    wiki_root = tmp_path / "wiki"
    plugin_root = tmp_path / "plugin"
    codex_home.mkdir()
    wiki_root.mkdir()
    plugin_root.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-thread-config.jsonl"
    _write_codex_thread(codex_home, thread_id="thread-config", rollout_path=rollout_path)
    config = {
        "project_root": str(project_root),
        "wiki_root": str(wiki_root),
        "codex_home": str(codex_home),
        "summary_mode": "heuristic",
    }
    config_path = plugin_root / "local_config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    expected_digest = codex_config_digest(config)
    original_build = codex_integration.build_finalize_artifacts

    def build_then_change_config(**kwargs):
        result = original_build(**kwargs)
        config_path.write_text(json.dumps({**config, "wiki_auto_mode": "off"}), encoding="utf-8")
        return result

    monkeypatch.setattr(codex_integration, "build_finalize_artifacts", build_then_change_config)

    with pytest.raises(CodexConfigChangedError):
        run_codex_thread_finalize_pipeline(
            thread_id="thread-config",
            codex_home=codex_home,
            project_root=project_root,
            wiki_root=wiki_root,
            summary_mode="heuristic",
            expected_config_digest=expected_digest,
            runtime_plugin_root=plugin_root,
        )


@pytest.mark.parametrize("variant", ["different-id", "starts-elsewhere", "changes-folder", "changes-owner", "valid"])
def test_hook_finalization_rechecks_actual_source_before_export(tmp_path, variant):
    root, home, plugin = tmp_path / "Approved", tmp_path / "codex", tmp_path / "plugin"
    other = tmp_path / "elsewhere"
    path = home / "sessions" / "rollout-thread-one.jsonl"
    _write_codex_thread(home, thread_id="thread-one", rollout_path=path)
    with sqlite3.connect(home / "state_5.sqlite") as db:
        # The index's folded path alone cannot establish ownership.
        db.execute("UPDATE threads SET cwd=?", (str(root).lower(),))
    header = {"id": "different" if variant == "different-id" else "thread-one",
              "cwd": str(other if variant == "starts-elsewhere" else root)}
    context = {"cwd": str(other if variant == "changes-folder" else root / "child")}
    body = "\n".join((
        json.dumps({"type": "session_meta", "payload": header}),
        path.read_text(encoding="utf-8"),
        json.dumps({"type": "turn_context", "payload": context}),
        json.dumps({"payload": {"type": "agent_message", "message": "late content"}}),
    ))
    if variant == "changes-owner":
        body += "\n" + json.dumps({"type": "session_meta", "payload": {"id": "another", "cwd": str(root)}})
    path.write_text(body + "\n", encoding="utf-8")
    config = {"project_root": str(root), "codex_home": str(home), "workspace_scope": "restricted"}
    plugin.mkdir()
    (plugin / "local_config.json").write_text(json.dumps(config), encoding="utf-8")

    def finalize():
        return run_codex_thread_finalize_pipeline(
            thread_id="thread-one", codex_home=home, project_root=root, wiki_root=tmp_path / "wiki",
            summary_mode="heuristic", expected_config_digest=codex_config_digest(config), runtime_plugin_root=plugin,
        )

    if variant == "valid":
        raw = json.loads(finalize().raw_export_path.read_text(encoding="utf-8"))
        assert raw["session"]["cwd"] == str(root)
        assert any("late content" in str(row) for row in raw["messages"])
    else:
        with pytest.raises(CodexWorkspaceMismatch):
            finalize()
        assert not [p for p in (root / "data/exports").rglob("*") if p.is_file()]
        assert not (root / "data/index/session_ledger.json").exists()


def test_codex_watcher_selects_idle_threads_once(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-thread-1.jsonl"
    _write_codex_thread(codex_home, thread_id="thread-1", rollout_path=rollout_path)
    state = CodexWatcherState(project_root / "data" / "index" / "codex_watcher_state.json")

    due = discover_due_codex_threads(
        codex_home=codex_home,
        state=state,
        idle_seconds=0,
        now=rollout_path.stat().st_mtime + 1,
    )
    state.mark_processed(due[0])
    second_due = discover_due_codex_threads(
        codex_home=codex_home,
        state=state,
        idle_seconds=0,
        now=rollout_path.stat().st_mtime + 1,
    )

    assert [thread.thread_id for thread in due] == ["thread-1"]
    assert second_due == []


def test_codex_finalize_summarizes_request_not_injected_workspace_context(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    rollout = codex_home / "sessions/rollout-test.jsonl"
    _write_codex_thread(codex_home, thread_id="test", rollout_path=rollout)
    context = {
        "type": "response_item",
        "payload": {"type": "message", "role": "user", "content": [{
            "type": "input_text",
            "text": "# AGENTS.md instructions\n<INSTRUCTIONS>Read RTK.md.</INSTRUCTIONS>\n"
                    "<environment_context><cwd>C:/repo</cwd></environment_context>",
        }]},
    }
    rollout.write_text(json.dumps(context) + "\n" + rollout.read_text(encoding="utf-8"), encoding="utf-8")
    original = rollout.read_bytes()
    result = run_codex_thread_finalize_pipeline(
        thread_id="test", codex_home=codex_home,
        project_root=tmp_path / "project", wiki_root=tmp_path / "wiki",
    )
    packet = json.loads(result.packet_json_path.read_text(encoding="utf-8"))
    assert packet["micro_summaries"][0]["request"] == "Build Codex support"
    assert "AGENTS.md" not in json.dumps(packet)
    assert "RTK.md" not in result.recovery_json_path.read_text(encoding="utf-8")
    raw = json.loads(result.raw_export_path.read_text(encoding="utf-8"))
    assert raw["session"]["excluded_context_message_ids"] == [1]
    assert [m["id"] for m in raw["messages"]] == [2, 3]
    assert rollout.read_bytes() == original


def test_codex_watcher_state_can_record_discovery_fingerprint(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-thread-1.jsonl"
    _write_codex_thread(codex_home, thread_id="thread-1", rollout_path=rollout_path)
    state = CodexWatcherState(project_root / "data" / "index" / "codex_watcher_state.json")
    # File timestamps and wall-clock reads can straddle Windows clock ticks.
    thread = discover_due_codex_threads(
        codex_home=codex_home, state=state, idle_seconds=0,
        now=rollout_path.stat().st_mtime + 1,
    )[0]
    fingerprint = thread.fingerprint
    rollout_path.write_text(rollout_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    state.mark_processed(thread, fingerprint=fingerprint)

    assert state.is_processed(thread) is False
