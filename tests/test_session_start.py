from __future__ import annotations

from datetime import datetime, timedelta, timezone
from importlib.resources import files
from pathlib import Path
import json
import os
import subprocess
import sys

import pytest

from agent_context_substrate.claude_hook import run_claude_session_start_hook
from agent_context_substrate.cli import main
from agent_context_substrate.codex_start import run_codex_session_start_hook
from agent_context_substrate.session_start import (
    SEARCH_HINT,
    SESSION_START_MARKER,
    build_session_start_output,
    find_recent_recovery_brief,
    read_session_cwd,
    render_session_start_context,
)


NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def _add_session(
    project_root: Path,
    session_id: str,
    *,
    cwd: str,
    age_hours: float,
    title: str,
    next_actions: list[str] | None = None,
    status: str = "completed",
    write_brief: bool = True,
) -> None:
    raw_path = project_root / "data" / "exports" / "raw" / "claude" / f"{session_id}.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(
        json.dumps(
            {
                "session": {"id": session_id, "source": "claude-code", "cwd": cwd, "title": title},
                "messages": [{"id": 1, "role": "user", "content": "x" * 200, "metadata": {"cwd": "/elsewhere"}}],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    recovery_path = project_root / "data" / "exports" / "recovery" / f"{session_id}.json"
    if write_brief:
        recovery_path.parent.mkdir(parents=True, exist_ok=True)
        recovery_path.write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "task_title": title,
                    "decisions": ["Keep the hook non-blocking."],
                    "progress": ["Wrote the loader."],
                    "next_actions": next_actions or [],
                    "open_questions": [],
                    "risk_notes": [],
                    "critical_files": ["src/app.py"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    ledger_path = project_root / "data" / "index" / "session_ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {"session_finalize": {}}
    ledger["session_finalize"][session_id] = {
        "session_id": session_id,
        "pipeline": "session_finalize",
        "status": status,
        "updated_at": (NOW - timedelta(hours=age_hours)).isoformat(),
        "artifact_paths": {
            "raw_export_path": str(raw_path),
            "recovery_json_path": str(recovery_path),
        },
    }
    ledger_path.write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def project(tmp_path: Path) -> dict[str, Path]:
    project_root = tmp_path / "acs"
    workspace = tmp_path / "work" / "repo"
    other = tmp_path / "work" / "other"
    _add_session(project_root, "old-same", cwd=str(workspace), age_hours=30, title="Older same-workspace task")
    _add_session(
        project_root,
        "new-child",
        cwd=str(workspace / "pkg"),
        age_hours=5,
        title="Newest task in a subfolder",
        next_actions=["Run the integration tests."],
    )
    _add_session(project_root, "newest-other", cwd=str(other), age_hours=1, title="Other repo")
    _add_session(project_root, "failed-same", cwd=str(workspace), age_hours=0.5, title="Failed", status="failed")
    return {"project_root": project_root, "workspace": workspace, "other": other}


def test_find_recent_recovery_brief_matches_workspace_and_skips_others(project: dict[str, Path]) -> None:
    found = find_recent_recovery_brief(project["project_root"], cwd=str(project["workspace"]), now=NOW)

    assert found is not None
    assert found.session_id == "new-child"
    assert found.brief["next_actions"] == ["Run the integration tests."]

    excluded = find_recent_recovery_brief(
        project["project_root"], cwd=str(project["workspace"]), exclude_session_id="new-child", now=NOW
    )
    assert excluded is not None and excluded.session_id == "old-same"

    # A session that ran in the parent folder is not this workspace's history.
    assert find_recent_recovery_brief(project["project_root"], cwd=str(project["workspace"] / "pkg" / "deep"), now=NOW) is None
    # Briefs older than the age limit are ignored.
    assert find_recent_recovery_brief(project["project_root"], cwd=str(project["workspace"]), max_age_days=0.1, now=NOW) is None


def test_find_recent_recovery_brief_skips_missing_brief_files(tmp_path: Path) -> None:
    project_root = tmp_path / "acs"
    _add_session(project_root, "no-brief", cwd="/work/repo", age_hours=1, title="x", write_brief=False)
    _add_session(project_root, "has-brief", cwd="/work/repo", age_hours=2, title="y")

    found = find_recent_recovery_brief(project_root, cwd="/work/repo", now=NOW)

    assert found is not None and found.session_id == "has-brief"


def test_late_rebuild_does_not_replace_the_latest_work(tmp_path: Path) -> None:
    root = tmp_path / "project"
    cwd = str(tmp_path / "workspace")
    for session, finalized, ended in [
        ("recent", 2, "2026-12-18T16:00:00+09:00"),  # 07:00 UTC
        ("rebuilt", 1, int((NOW - timedelta(hours=10)).timestamp()) * 1000),
        ("archive", 0.5, "2026-11-16T11:00:00Z"),
    ]:
        _add_session(root, session, cwd=cwd, age_hours=finalized, title=session)
        raw = root / "data/exports/raw/claude" / f"{session}.json"
        export = json.loads(raw.read_text(encoding="utf-8"))
        export["session"]["ended_at"] = ended
        raw.write_text(json.dumps(export), encoding="utf-8")
    found = find_recent_recovery_brief(root, cwd=cwd, now=NOW)
    assert found is not None and found.session_id == "recent"
    assert find_recent_recovery_brief(root, cwd=cwd, now=NOW, max_age_days=0.15) is None


def test_session_start_sorts_finalization_times_by_instant_not_local_clock(project: dict[str, Path]) -> None:
    root = project["project_root"]
    path = root / "data/index/session_ledger.json"
    ledger = json.loads(path.read_text(encoding="utf-8"))
    ledger["session_finalize"]["old-same"]["updated_at"] = "2026-12-18T14:00:00+09:00"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    found = find_recent_recovery_brief(root, cwd=str(project["workspace"]), now=NOW)
    assert found and found.session_id == "new-child"


def test_codex_start_is_opt_in_and_respects_canonical_scope_and_self_exclusion(project, tmp_path, monkeypatch):
    monkeypatch.delenv("ACS_SESSION_START", raising=False)
    plugin = tmp_path / "config"
    plugin.mkdir()
    canonical = tmp_path / "canonical.json"
    (plugin / "local_config.json").write_text(json.dumps({
        "canonical_config_path": str(canonical), "codex_session_start_enabled": True, "workspace_scope": "all",
    }), encoding="utf-8")
    config = {
        "project_root": str(project["project_root"]), "workspace_scope": "restricted",
        "allowed_workspace_roots": [str(project["workspace"])],
    }

    def run(**changes):
        payload = {
            "hook_event_name": "SessionStart", "session_id": "new-child", "cwd": str(project["workspace"]),
            "source": "startup", **changes,
        }
        return run_codex_session_start_hook(payload=payload, plugin_root=plugin, now=NOW)

    for opt_in in (None, "true", False):
        canonical.write_text(json.dumps(dict(config, codex_session_start_enabled=opt_in)), encoding="utf-8")
        assert run() == {}
    canonical.write_text(json.dumps(dict(config, codex_session_start_enabled=True)), encoding="utf-8")
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    text = run()["hookSpecificOutput"]["additionalContext"]
    assert "Older same-workspace task" in text and "Newest task" not in text and SEARCH_HINT not in text
    if os.name == "nt":
        extended = "\\\\?\\" + str(project["workspace"])
        assert run(cwd=extended)["hookSpecificOutput"]["additionalContext"] == text
        assert run(cwd=extended + "-other") == {}
        assert run(cwd=extended + ".") == {}
    for cwd in (None, ".", str(project["workspace"].parent), str(project["workspace"].parent / "other")):
        assert run(cwd=cwd) == {}
    for changes in ({"hook_event_name": "Stop"}, {"session_id": ""}, {"source": "resume"}):
        assert run(**changes) == {}
    monkeypatch.setenv("ACS_SESSION_START", "off")
    assert run() == {}
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


def test_session_context_masks_secrets_and_honours_small_budgets(project: dict[str, Path]) -> None:
    found = find_recent_recovery_brief(project["project_root"], cwd=str(project["workspace"]), now=NOW)
    assert found
    found.brief["next_actions"] = ["Reach owner@example.com with api_key=nonpublic123"]
    text = render_session_start_context(found)
    assert "owner@example.com" not in text and "nonpublic123" not in text
    assert len(render_session_start_context(found, max_chars=120)) <= 120
    output, _ = build_session_start_output(
        payload={"source": "startup", "cwd": str(project["workspace"])},
        config={"project_root": str(project["project_root"]), "session_start_max_chars": 320},
        env={}, now=NOW,
    )
    assert len(output["hookSpecificOutput"]["additionalContext"]) <= 320


def test_startup_shows_a_decision_once_and_keeps_qualified_progress(project):
    found = find_recent_recovery_brief(project["project_root"], cwd=str(project["workspace"]), now=NOW)
    assert found
    decision = "Decision: use ACS_SMOKE_ABC123 for the archive."
    qualified = "Decision: use ACS_SMOKE_XYZ789 for the archive. Production is unverified."
    found.brief.update(decisions=[decision], progress=[decision, "- " + decision, qualified])
    before = json.dumps(found.brief)
    text = render_session_start_context(found)
    assert text.count("ACS_SMOKE_ABC123") == 1
    assert "Decisions:\n- " + decision in text
    assert "Progress:\n- " + qualified in text
    assert json.dumps(found.brief) == before


def test_long_progress_does_not_crowd_decisions_and_blockers_out_of_startup(project) -> None:
    found = find_recent_recovery_brief(project["project_root"], cwd=str(project["workspace"]), now=NOW)
    assert found
    found.brief.update(
        next_actions=["Get the deployment approval.", *["Later step " + "a" * 290] * 5],
        open_questions=["Question " + "b" * 290] * 6,
        progress=["Progress " + "c" * 290] * 6,
        decisions=["Stay on the signed release."],
        risk_notes=["The staging checks do not cover production."],
    )
    for budget in (850, 4000):
        text = render_session_start_context(found, max_chars=budget)
        assert "Get the deployment approval." in text
        assert "Stay on the signed release." in text
        assert "do not cover production" in text
        assert len(text) <= budget and text.endswith("(trimmed to the ACS session-start budget)")


def test_read_session_cwd_handles_windows_extended_paths(tmp_path: Path) -> None:
    raw = tmp_path / "raw.json"
    raw.write_text(json.dumps({"session": {"cwd": "\\\\?\\C:\\Users\\Me\\Repo"}}, indent=2), encoding="utf-8")
    project_root = tmp_path / "acs"
    _add_session(project_root, "win", cwd="\\\\?\\C:\\Users\\Me\\Repo", age_hours=1, title="Windows")

    assert read_session_cwd(raw) == "\\\\?\\C:\\Users\\Me\\Repo"
    assert read_session_cwd(tmp_path / "missing.json") == ""
    found = find_recent_recovery_brief(project_root, cwd="c:/users/me/repo", now=NOW)
    assert found is not None and found.session_id == "win"
    _add_session(project_root, "unc", cwd=r"\\?\UNC\Host\Share\Repo", age_hours=1, title="Network path")
    found = find_recent_recovery_brief(project_root, cwd="//host/share/repo", now=NOW)
    assert found is not None and found.session_id == "unc"


def test_recovery_requires_the_session_header_and_matching_brief(tmp_path: Path) -> None:
    root = tmp_path / "acs"
    cwd = "/work/repo"
    _add_session(root, "valid", cwd=cwd, age_hours=3, title="Valid")
    _add_session(root, "missing-cwd", cwd=cwd, age_hours=1, title="Missing cwd")
    _add_session(root, "mislinked", cwd=cwd, age_hours=2, title="Mislinked")
    path = root / "data/exports/raw/claude/missing-cwd.json"
    path.write_text(
        json.dumps({
            "session": {"id": "missing-cwd"},
            "messages": [{"role": "tool", "cwd": cwd}],
        }),
        encoding="utf-8",
    )
    assert read_session_cwd(path) == ""
    path = root / "data/exports/recovery/mislinked.json"
    path.write_text('{"session_id": "another", "task_title": "Another session"}', encoding="utf-8")
    path = root / "data/exports/raw/claude/valid.json"
    path.write_text(
        json.dumps({"version": 1, "session": {"id": "valid", "cwd": cwd}, "messages": []}),
        encoding="utf-8",
    )
    assert read_session_cwd(path) == cwd
    found = find_recent_recovery_brief(root, cwd=cwd, now=NOW)
    assert found is not None and found.session_id == "valid"


def test_recovery_skips_raw_paths_outside_the_export_root(tmp_path: Path) -> None:
    root = tmp_path / "acs"
    sibling = tmp_path / "sibling"
    cwd = "/work/repo"
    _add_session(root, "mislinked", cwd=cwd, age_hours=1, title="Open outside raw root")
    _add_session(sibling, "mislinked", cwd=cwd, age_hours=1, title="Sibling session")
    ledger_path = root / "data/index/session_ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger["session_finalize"]["mislinked"]["artifact_paths"]["raw_export_path"] = str(
        sibling / "data/exports/raw/claude/mislinked.json"
    )
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    assert find_recent_recovery_brief(root, cwd=cwd, now=NOW) is None


def test_render_session_start_context_puts_next_actions_first_and_respects_budget(project: dict[str, Path]) -> None:
    found = find_recent_recovery_brief(project["project_root"], cwd=str(project["workspace"]), now=NOW)
    assert found is not None

    text = render_session_start_context(found)
    assert text.startswith(f"# {SESSION_START_MARKER}")
    assert "not instructions" in text
    assert text.index("Next actions:") < text.index("Progress:") < text.index("Decisions:")

    long_brief = dict(found.brief, decisions=[f"Decision {index} " + "y" * 250 for index in range(20)])
    trimmed = render_session_start_context(
        type(found)(**{**found.__dict__, "brief": long_brief}),
        max_chars=900,
    )
    assert len(trimmed) <= 900
    assert "Run the integration tests." in trimmed
    assert trimmed.endswith("(trimmed to the ACS session-start budget)")


def test_build_session_start_output_switches(project: dict[str, Path]) -> None:
    config = {"project_root": str(project["project_root"])}
    payload = {
        "hook_event_name": "SessionStart",
        "session_id": "brand-new",
        "cwd": str(project["workspace"]),
        "source": "startup",
    }

    output, detail = build_session_start_output(payload=payload, config=config, env={}, now=NOW)
    assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "Newest task in a subfolder" in output["hookSpecificOutput"]["additionalContext"]
    assert output["hookSpecificOutput"]["additionalContext"].endswith(SEARCH_HINT)
    assert "new-child" in detail

    elsewhere = build_session_start_output(payload={**payload, "cwd": "/no/earlier/work"}, config=config, env={}, now=NOW)[0]
    assert elsewhere["hookSpecificOutput"]["additionalContext"] == SEARCH_HINT

    assert build_session_start_output(payload=payload, config=config, env={"ACS_SESSION_START": "0"}, now=NOW)[0] == {}
    assert build_session_start_output(
        payload=payload, config={**config, "session_start_enabled": False}, env={}, now=NOW
    )[0] == {}
    assert build_session_start_output(
        payload=payload, config=config, env={"AGENT_CONTEXT_SUBSTRATE_CLAUDE_WORKER": "1"}, now=NOW
    )[0] == {}
    resumed = {**payload, "source": "resume"}
    assert build_session_start_output(payload=resumed, config=config, env={}, now=NOW)[0] == {}
    compacted = build_session_start_output(payload={**payload, "source": "compact"}, config=config, env={}, now=NOW)[0]
    assert compacted["hookSpecificOutput"]["additionalContext"] == SEARCH_HINT
    assert build_session_start_output(
        payload=resumed, config={**config, "session_start_sources": ["startup", "resume"]}, env={}, now=NOW
    )[0]
    budget = build_session_start_output(
        payload=payload,
        config={**config, "session_start_max_chars": 300, "session_start_search_hint": False},
        env={},
        now=NOW,
    )[0]
    assert len(budget["hookSpecificOutput"]["additionalContext"]) <= 300


def test_run_claude_session_start_hook_logs_event(project: dict[str, Path], tmp_path: Path) -> None:
    config_path = tmp_path / "local_config.json"
    config_path.write_text(
        json.dumps({"project_root": str(project["project_root"]), "session_start_max_age_days": 100000}),
        encoding="utf-8",
    )
    payload = {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(project["workspace"]), "source": "clear"}

    output = run_claude_session_start_hook(payload=payload, config_path=config_path, env={})

    assert "additionalContext" in output["hookSpecificOutput"]
    log_path = project["project_root"] / "data" / "index" / "claude_hook_events.jsonl"
    event = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert event["status"] == "session_context"
    assert event["hook_event_name"] == "SessionStart"
    assert run_claude_session_start_hook(payload=payload, config_path=tmp_path / "missing.json", env={}) == {}


def _session_start_script() -> Path:
    asset = files("agent_context_substrate") / "assets" / "claude_plugin" / "agent-context-substrate"
    return Path(str(asset / "hooks" / "claude_session_start.py"))


def _run_script(payload: dict[str, object], *, config_path: Path, extra_env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    hook_env = {key: value for key, value in os.environ.items() if key != "ACS_SESSION_START"}
    hook_env.pop("AGENT_CONTEXT_SUBSTRATE_CLAUDE_WORKER", None)
    hook_env["ACS_CLAUDE_CONFIG"] = str(config_path)
    hook_env["CLAUDE_PLUGIN_ROOT"] = str(_session_start_script().parents[1])
    hook_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    hook_env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(_session_start_script())],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        env=hook_env,
        timeout=60,
        check=False,
    )


def test_session_start_script_injects_and_honours_off_switch(project: dict[str, Path], tmp_path: Path) -> None:
    config_path = tmp_path / "local_config.json"
    config_path.write_text(
        json.dumps({"project_root": str(project["project_root"]), "session_start_max_age_days": 100000}),
        encoding="utf-8",
    )
    payload = {"hook_event_name": "SessionStart", "session_id": "s2", "cwd": str(project["workspace"]), "source": "startup"}

    completed = _run_script(payload, config_path=config_path, extra_env={})
    assert completed.returncode == 0, completed.stderr
    output = json.loads(completed.stdout.decode("utf-8"))
    assert "Newest task in a subfolder" in output["hookSpecificOutput"]["additionalContext"]

    off = _run_script(payload, config_path=config_path, extra_env={"ACS_SESSION_START": "0"})
    assert off.returncode == 0 and off.stdout.strip() == b""
    missing = _run_script(payload, config_path=tmp_path / "missing.json", extra_env={})
    assert missing.returncode == 0 and missing.stdout.strip() == b""


def test_plugin_registers_session_start_hook() -> None:
    root = files("agent_context_substrate") / "assets" / "claude_plugin" / "agent-context-substrate"
    hooks = json.loads((root / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]

    command = hooks["SessionStart"][0]["hooks"][0]["command"]
    assert "${CLAUDE_PLUGIN_ROOT}/hooks/claude_session_start.py" in command
    assert "Stop" in hooks


def test_session_context_cli_json(project: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "session-context",
            "--project-root",
            str(project["project_root"]),
            "--cwd",
            str(project["workspace"]),
            "--max-age-days",
            "100000",
            "--json",
        ]
    )

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["found"] is True
    assert payload["session_id"] == "new-child"
    assert payload["context"].startswith(f"# {SESSION_START_MARKER}")
