from datetime import datetime, timezone
import gzip
import json
import os
import subprocess

import pytest

from agent_context_substrate.memory_pointers import expand_memory, import_memory
from agent_context_substrate.ui_memory import evidence, memory


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def scoped_memory(tmp_path):
    data = tmp_path / "data"
    raw = data / "exports/raw/codex/a.json"
    cwd = str(tmp_path / "work")
    _write(
        raw,
        {
            "session": {"id": "a", "source": "codex", "cwd": cwd},
            "messages": [
                {"id": 1, "role": "user", "content": "Fix the hook", "timestamp": "2026-01-01T10:00:00Z"},
                {"id": 2, "role": "tool", "content": "3 passed", "timestamp": "2026-01-01T10:01:00Z"},
                {
                    "id": 3,
                    "role": "assistant",
                    "content": "Fixed the hook. token=secret-example-1234567890",
                    "timestamp": "2026-01-01T10:02:00Z",
                },
                {"id": 4, "role": "user", "content": "Outside the selected evidence"},
            ],
        },
    )
    _write(
        data / "atoms/claims.jsonl",
        {
            "atom_id": "queue-fix",
            "session_id": "a",
            "evidence_message_ids": [3],
            "text": "Fixed hook",
        },
    )
    spec = {
        "project_id": "acs",
        "aliases": [cwd],
        "tasks": [
            {"id": "hook", "title": "Stop hook", "topic": "codex", "episodes": ["check"]},
            {"id": "queue", "title": "Job queue", "episodes": ["check"]},
        ],
        "episodes": [
            {
                "id": "check",
                "source": "codex",
                "session_id": "a",
                "start": 1,
                "end": 3,
                "atoms": ["claim:queue-fix"],
            },
        ],
        "relations": [{"type": "depends_on", "source": "hook", "target": "queue", "evidence": "check"}],
    }
    import_memory(tmp_path, spec, now=datetime(2026, 1, 2, tzinfo=timezone.utc))
    return raw, spec


def test_memory_view_uses_project_links_and_excludes_source_text(tmp_path, scoped_memory):
    before = {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()}
    view = memory(tmp_path, "acs", "codex queue-fix")
    assert view["tasks"] == [
        {"id": "hook", "title": "Stop hook", "status": "completed", "parent": "codex"},
        {"id": "queue", "title": "Job queue", "status": "completed", "parent": None},
    ]
    assert view["verified"] == "2026-01-01T10:01:00+00:00"
    assert len(view["events"]) == 1
    event = view["events"][0]
    assert event["tasks"] == ["hook", "queue"]
    assert event["task"] == "hook"
    assert event["time"] == "2026-01-01T10:02:00+00:00"
    assert event["relations"] == ["Stop hook → depends on → Job queue (active)"]
    assert event["history"] == ["Revision 1 · 2026-01-02T00:00:00+00:00"]
    assert event["reason"].startswith("Matched topic, evidence ID.")
    assert "secret-example" not in json.dumps(view)
    assert "3 passed" not in json.dumps(view)
    assert memory(tmp_path, "acs", "secret-example")["events"] == []

    source = json.loads(evidence(tmp_path, "acs", "check"))
    assert [row["id"] for row in source] == [1, 2, 3]
    assert "Fixed the hook." in source[-1]["content"]
    assert "secret-example" not in source[-1]["content"]
    assert before == {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()}


def test_memory_evidence_rejects_traversal_foreign_scope_and_unsealed_changes(tmp_path, scoped_memory):
    raw, _ = scoped_memory
    with pytest.raises(ValueError):
        memory(tmp_path, "../acs")
    with pytest.raises(ValueError):
        evidence(tmp_path, "acs", "../outside")
    assert memory(tmp_path, "another") == {"tasks": [], "events": [], "verified": None}
    with pytest.raises(FileNotFoundError):
        evidence(tmp_path, "another", "check")

    content = json.loads(raw.read_text(encoding="utf-8"))
    foreign = raw.with_name("foreign.json")
    _write(foreign, dict(content, session={"id": "foreign", "source": "codex", "cwd": str(tmp_path / "other")}))
    import_memory(
        tmp_path,
        {
            "project_id": "another",
            "aliases": [str(tmp_path / "other")],
            "tasks": [{"id": "unrelated", "title": "Unrelated", "episodes": ["another-check"]}],
            "episodes": [{"id": "another-check", "source": "codex", "session_id": "foreign", "start": 1, "end": 3}],
        },
    )
    assert evidence(tmp_path, "another", "another-check")
    with pytest.raises(FileNotFoundError):
        evidence(tmp_path, "acs", "another-check")

    content["messages"][0]["content"] = "Changed after import"
    _write(raw, content)
    assert memory(tmp_path, "acs")["verified"] is None
    with pytest.raises(ValueError, match="changed"):
        evidence(tmp_path, "acs", "check")


def test_replacement_history_and_archived_source(tmp_path, scoped_memory):
    raw, spec = scoped_memory
    spec["episodes"][0].update(id="current", replaces="check")
    for task in spec["tasks"]:
        task["episodes"] = ["current"]
    spec["relations"][0]["evidence"] = "current"
    import_memory(tmp_path, dict(spec, base_revision=1), now=datetime(2026, 1, 4, tzinfo=timezone.utc))
    raw.with_suffix(".json.gz").write_bytes(gzip.compress(raw.read_bytes()))
    raw.unlink()
    assert memory(tmp_path, "acs")["events"][0]["history"] == [
        "Revision 2 · 2026-01-04T00:00:00+00:00",
        "Replaces check",
    ]
    assert "3 passed" in evidence(tmp_path, "acs", "current")
    with pytest.raises(FileNotFoundError):
        evidence(tmp_path, "acs", "check")


def test_tool_flags_and_commentary_do_not_masquerade_as_verified_completion(tmp_path, scoped_memory):
    raw, _ = scoped_memory
    content = json.loads(raw.read_text(encoding="utf-8"))
    content["messages"][1]["is_error"] = True
    content["messages"][2]["phase"] = "commentary"
    _write(raw, content)
    view = memory(tmp_path, "acs")
    assert view["verified"] is None
    assert view["tasks"][0]["status"] == "blocked"
    assert "is_error" not in evidence(tmp_path, "acs", "check")
    assert "is_error" not in expand_memory(tmp_path, "acs", "episode:check").content

    content["messages"][1]["is_error"] = False
    _write(raw, content)
    view = memory(tmp_path, "acs")
    assert view["verified"] == "2026-01-01T10:01:00+00:00"
    assert view["tasks"][0]["status"] == "active"


def test_export_alias_is_rejected_even_inside_data(tmp_path, scoped_memory):
    raw, _ = scoped_memory
    directory = raw.parent
    redirected = directory.with_name("other-codex")
    directory.rename(redirected)
    if os.name == "nt":
        creation = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "New-Item -ItemType Junction -Path $env:ACS_TEST_LINK -Target $env:ACS_TEST_TARGET",
            ],
            env=dict(os.environ, ACS_TEST_LINK=str(directory), ACS_TEST_TARGET=str(redirected)),
            capture_output=True,
        )
        if creation.returncode:
            pytest.skip("Cannot create a Windows directory junction")
    else:
        directory.symlink_to(redirected, target_is_directory=True)
    assert raw.is_file()
    assert memory(tmp_path, "acs")["events"][0]["reason"] == "Source restricted"
    with pytest.raises(PermissionError):
        evidence(tmp_path, "acs", "check")


def test_console_project_scope_and_cli_evidence_match(tmp_path, scoped_memory, capsys):
    from agent_context_substrate.cli import main
    from agent_context_substrate.ui import Console

    console = Console(tmp_path, tmp_path / "wiki", "acs")
    _write(tmp_path / "data/memory/other.json", {"project_id": "other", "versions": [], "schema_version": 1})
    assert console.projects() == ["acs"]
    with pytest.raises(PermissionError):
        console.query("evidence", project="other", item="check")
    args = ["ui", "--project-root", str(tmp_path), "--memory-project", "acs", "--json"]
    for action in ("memory", "evidence"):
        assert main([*args, action, "--item", "check"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result == console.query(action, project="acs", item="check")
        assert "secret-example" not in str(result)
