import json
import sqlite3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_context_substrate.integration import run_session_finalize_pipeline  # noqa: E402
from agent_context_substrate.recovery import (  # noqa: E402
    RecoveryBrief,
    RecoveryQualityIssue,
    RecoveryQualityReport,
    build_recovery_brief,
    evaluate_recovery_brief_quality,
)


def _build_sample_state_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            user_id TEXT,
            model TEXT,
            model_config TEXT,
            system_prompt TEXT,
            parent_session_id TEXT,
            started_at REAL NOT NULL,
            ended_at REAL,
            end_reason TEXT,
            message_count INTEGER DEFAULT 0,
            tool_call_count INTEGER DEFAULT 0,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            cache_read_tokens INTEGER DEFAULT 0,
            cache_write_tokens INTEGER DEFAULT 0,
            reasoning_tokens INTEGER DEFAULT 0,
            billing_provider TEXT,
            billing_base_url TEXT,
            billing_mode TEXT,
            estimated_cost_usd REAL,
            actual_cost_usd REAL,
            cost_status TEXT,
            cost_source TEXT,
            pricing_version TEXT,
            title TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL NOT NULL,
            token_count INTEGER,
            finish_reason TEXT,
            reasoning TEXT,
            reasoning_details TEXT,
            codex_reasoning_items TEXT
        )
        """
    )
    cur.execute(
        "INSERT INTO sessions (id, source, started_at, message_count, title) VALUES (?, ?, ?, ?, ?)",
        ("session-1", "telegram", 1776395277.0, 5, "Recovery brief planning"),
    )
    cur.executemany(
        "INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        [
            (1, "session-1", "user", "Attach agent-context-substrate to Hermes Agent and recover previous work quickly.", 1776395278.0),
            (2, "session-1", "assistant", "I will inspect state.db and the plugin/context-engine extension points.", 1776395280.0),
            (3, "session-1", "assistant", "Key files: /home/example/.hermes/hermes-agent/hermes_state.py, gateway/run.py, hermes_cli/plugins.py", 1776395282.0),
            (4, "session-1", "assistant", "Next step: build recovery.py so /wiki-resume can show a compact packet summary.", 1776395283.0),
            (5, "session-1", "user", "Export a short recovery brief after finalize.", 1776395284.0),
        ],
    )
    conn.commit()
    conn.close()


def test_build_recovery_brief_reads_packet_and_exports_json(tmp_path, monkeypatch) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    wiki_root = tmp_path / "wiki"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)

    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    _build_sample_state_db(hermes_home / "state.db")

    integration_result = run_session_finalize_pipeline(
        session_id="session-1",
        project_root=project_root,
        wiki_root=wiki_root,
        promotion_mode="full",
    )
    brief = build_recovery_brief(
        session_id="session-1",
        project_root=project_root,
        wiki_root=wiki_root,
        max_items=2,
    )

    assert integration_result.recovery_json_path.exists()
    assert brief.session_id == "session-1"
    assert brief.packet_id == "session-1"
    assert brief.task_title == "Recovery brief planning"
    assert brief.recovery_json_path == integration_result.recovery_json_path
    assert len(brief.critical_files) <= 2
    assert len(brief.related_pages) == 2
    assert len(brief.provenance) <= 2

    payload = json.loads(brief.recovery_json_path.read_text(encoding="utf-8"))
    assert payload["packet_id"] == "session-1"
    assert payload["task_title"] == "Recovery brief planning"
    assert payload["related_pages"] == brief.related_pages
    assert payload["quality_gate"] == brief.quality_gate.to_dict()
    assert payload["quality_gate"]["ok"] is True
    assert payload["quality_gate"]["score"] >= 0.8


def test_evaluate_recovery_brief_quality_reports_missing_resume_fields(tmp_path) -> None:
    brief = RecoveryBrief(
        session_id="session-1",
        packet_id="packet-1",
        task_title="",
        macro_context="",
        decisions=[],
        progress=[],
        critical_files=[],
        open_questions=[],
        next_actions=[],
        related_pages=[],
        provenance=[],
        recovery_json_path=tmp_path / "recovery.json",
    )

    report = evaluate_recovery_brief_quality(brief)

    assert report == RecoveryQualityReport(
        score=0.0,
        issues=[
            RecoveryQualityIssue(
                code="missing_task_title",
                severity="error",
                message="Recovery brief needs a task title so the user can identify the workstream.",
            ),
            RecoveryQualityIssue(
                code="missing_macro_context",
                severity="error",
                message="Recovery brief needs macro_context describing what was happening.",
            ),
            RecoveryQualityIssue(
                code="missing_work_state",
                severity="error",
                message="Recovery brief needs decisions or progress to show the last concrete state.",
            ),
            RecoveryQualityIssue(
                code="missing_active_context",
                severity="warning",
                message="Recovery brief should include critical files or related pages for fast re-entry.",
            ),
            RecoveryQualityIssue(
                code="missing_next_step",
                severity="warning",
                message="Recovery brief should include next_actions or open_questions for the next safe action.",
            ),
            RecoveryQualityIssue(
                code="missing_provenance",
                severity="error",
                message="Recovery brief needs provenance back to raw session messages or packet evidence.",
            ),
        ],
    )
    assert not report.ok


def _finalize_sample_session(tmp_path, monkeypatch) -> tuple[Path, Path]:
    project_root = tmp_path / "project"
    project_root.mkdir()
    wiki_root = tmp_path / "wiki"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    _build_sample_state_db(hermes_home / "state.db")
    run_session_finalize_pipeline(session_id="session-1", project_root=project_root, wiki_root=wiki_root)
    return project_root, wiki_root


def _unit_v2_path(project_root: Path) -> Path:
    from agent_context_substrate.ledger import SessionLedger

    ledger = SessionLedger(project_root / "data" / "index" / "session_ledger.json")
    record = ledger.get_record("session-1", "session_finalize")
    recorded = record.artifact_paths.get("summary_unit_path") if record else None
    return Path(recorded) if recorded else project_root / "data" / "exports" / "summaries" / "session-1-unit-v2.json"


def test_build_recovery_brief_uses_unit_summary_v2_next_actions(tmp_path, monkeypatch) -> None:
    from agent_context_substrate.models import EvidenceBackedText, UnitSummaryV2

    project_root, wiki_root = _finalize_sample_session(tmp_path, monkeypatch)
    unit_path = _unit_v2_path(project_root)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit = UnitSummaryV2(
        unit_id="unit-1",
        session_id="session-1",
        title="Recovery brief planning",
        goal="Recover previous work quickly",
        state="recovery.py drafted; export not wired yet",
        decisions=[EvidenceBackedText(text="Keep recovery briefs under data/exports", evidence_message_ids=[2], confidence=0.9)],
        next_actions=["Wire export_recovery_brief into finalize", "  wire EXPORT_recovery_brief into finalize  "],
        open_questions=["Should /wiki-resume page through older briefs?"],
        risk_notes=["state.db schema may change between Hermes releases"],
    )
    unit_path.write_text(json.dumps(unit.to_dict(), ensure_ascii=False), encoding="utf-8")

    brief = build_recovery_brief(session_id="session-1", project_root=project_root, wiki_root=wiki_root)

    assert brief.summary_source == "unit_summary_v2"
    # The explicit V2 next action leads, and the whitespace/case variant is deduplicated.
    assert brief.next_actions[0] == "Wire export_recovery_brief into finalize"
    assert sum(1 for action in brief.next_actions if "export_recovery_brief" in action.casefold()) == 1
    assert "Should /wiki-resume page through older briefs?" in brief.open_questions
    assert "Keep recovery briefs under data/exports" in brief.decisions
    assert brief.risk_notes == ["state.db schema may change between Hermes releases"]
    assert not any(issue.code == "missing_next_step" for issue in brief.quality_gate.issues)
    payload = json.loads(brief.recovery_json_path.read_text(encoding="utf-8"))
    assert payload["summary_source"] == "unit_summary_v2"
    assert payload["risk_notes"] == brief.risk_notes


def test_build_recovery_brief_ignores_unreadable_unit_summary_v2(tmp_path, monkeypatch) -> None:
    project_root, wiki_root = _finalize_sample_session(tmp_path, monkeypatch)
    unit_path = _unit_v2_path(project_root)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text("{not json", encoding="utf-8")

    brief = build_recovery_brief(session_id="session-1", project_root=project_root, wiki_root=wiki_root)

    assert brief.summary_source == "packet"
    assert brief.risk_notes == []


def test_rebuild_recovery_briefs_cli_backfills_and_skips_missing_packets(tmp_path, monkeypatch, capsys) -> None:
    from agent_context_substrate.cli import main
    from agent_context_substrate.ledger import SessionLedger
    from agent_context_substrate.models import UnitSummaryV2

    project_root, wiki_root = _finalize_sample_session(tmp_path, monkeypatch)
    recovery_path = project_root / "data" / "exports" / "recovery" / "session-1.json"
    original = recovery_path.read_text(encoding="utf-8")
    unit_path = _unit_v2_path(project_root)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit = UnitSummaryV2(
        unit_id="unit-1",
        session_id="session-1",
        title="Recovery brief planning",
        goal="Recover previous work quickly",
        state="in progress",
        next_actions=["Ship the backfill"],
    )
    unit_path.write_text(json.dumps(unit.to_dict()), encoding="utf-8")
    SessionLedger(project_root / "data" / "index" / "session_ledger.json").mark_completed(
        session_id="gone",
        pipeline="session_finalize",
        artifact_paths={"packet_json_path": str(tmp_path / "missing" / "gone.json")},
    )
    base = ["rebuild-recovery-briefs", "--project-root", str(project_root), "--wiki-root", str(wiki_root), "--json"]

    assert main([*base, "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["rebuilt"] == 1
    assert dry["skipped_missing_packet"] == ["gone"]
    assert dry["summary_source_after"] == {"unit_summary_v2": 1}
    assert recovery_path.read_text(encoding="utf-8") == original

    assert main(base) == 0
    json.loads(capsys.readouterr().out)
    payload = json.loads(recovery_path.read_text(encoding="utf-8"))
    assert payload["summary_source"] == "unit_summary_v2"
    assert payload["next_actions"][0] == "Ship the backfill"
