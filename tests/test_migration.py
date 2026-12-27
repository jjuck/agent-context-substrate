"""#38 cutover and recovery exercises use only disposable synthetic ACS workspaces."""

from __future__ import annotations

import hashlib
import json

import pytest

from agent_context_substrate import migration
from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.cli import main
from agent_context_substrate.memory_pointers import import_memory
from agent_context_substrate.migration import Migration
from agent_context_substrate.migration_route import routed_search
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit
from test_memory_pointers import day, project as project_fixture  # noqa: F401


@pytest.fixture
def pilot(tmp_path, request):
    import_memory(tmp_path, request.getfixturevalue("project_fixture"), now=day(1))
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "Manual.md").write_bytes(b"# Local\r\nhand edited\r\n")
    return Migration(tmp_path, wiki, "acs")


def files(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_pilot_end_to_end_cli(pilot, tmp_path, capsys):
    queries = tmp_path / "queries.json"
    queries.write_text('["Decoder", "Stop failure"]')
    paths = ["--project-root", str(tmp_path), "--wiki-root", str(pilot.wiki)]
    original = files(tmp_path)

    def run(*args):
        assert main(list(args) + paths) == 0
        return json.loads(capsys.readouterr().out)

    def search():
        return run("search-knowledge", "--rollout-project", "acs", "--query", "Decoder", "--json")

    assert "route:legacy" in search()[0]["provenance"]
    report = run("migration", "prepare", "--project-id", "acs", "--queries", str(queries))
    assert report["phase"] == "ready" and report["report"]["safe"]
    assert "Decoder" not in json.dumps(report) and str(tmp_path) not in json.dumps(report)
    assert report["report"]["comparisons"][0]["legacy_hit_ids"]
    assert report["report"]["comparisons"][0]["scoped_hit_ids"]
    assert pilot.status() == report
    with pytest.raises(ValueError):
        pilot.activate("different")
    run("migration", "activate", "--project-id", "acs", "--reviewed-run", report["run"])
    active = search()[0]
    assert "route:legacy" not in active["provenance"]
    detail = run("expand-hit", "--memory-project", "acs", "--hit-id", active["hit_id"], "--json")
    assert "Decoder fix" in detail["content"] and "private tail" not in detail["content"]
    assert run("migration", "rollback", "--project-id", "acs")["phase"] == "rolled_back"
    assert "route:legacy" in search()[0]["provenance"]
    assert pilot.rollback()["phase"] == "rolled_back"
    for path, contents in original.items():
        assert (tmp_path / path).read_bytes() == contents


def test_interrupted_compare_resume_and_changed_input(pilot, monkeypatch):
    def interrupt(*args):
        raise InterruptedError

    with monkeypatch.context() as ctx:
        ctx.setattr(migration, "compare", interrupt)
        with pytest.raises(InterruptedError):
            pilot.prepare(["Decoder"])
    pending = pilot.status()
    assert pending["phase"] == "building" and pilot.route() == "legacy"
    with pytest.raises(ValueError, match="resume"):
        pilot.prepare(["other"])
    result = pilot.prepare(["Decoder"])
    assert pending["run"] == result["run"]
    page = pilot.wiki / "Manual.md"
    page.write_text("new manual edit")
    with pytest.raises(ValueError, match="changed"):
        pilot.activate(result["run"])
    assert page.read_text() == "new manual edit"
    again = pilot.prepare(["Decoder"])
    assert again["run"] != result["run"]
    assert pilot.activate(again["run"])["phase"] == "active"


def test_approval_after_cutover_survives_rollback_replay_and_reactivation(pilot):
    root = pilot.root
    paths = HarnessPaths(project_root=root)
    pilot.activate(pilot.prepare(["Decoder"])["run"])
    old = routed_search("Decoder", root, pilot.wiki, "acs", 5)[0]
    proposal, _ = propose_atom_revision(
        paths=paths,
        kind="revise",
        target="c1",
        new_text="Updated conclusion",
        evidence_refs=["codex:a:3"],
        event_time=day(2).isoformat(),
        now=day(2),
        reason="late correction",
    )
    review_atom_revision(paths=paths, event_id=proposal.event_id, decision="approved", now=day(3))
    approved = files(root / "data/atoms")
    assert not routed_search("Decoder", root, pilot.wiki, "acs", 5)
    pilot.rollback()
    assert pilot.replay()["approved"] == 1
    assert not routed_search("Decoder", root, pilot.wiki, "acs", 5)
    again = pilot.prepare(["Decoder", "validation"])
    assert again["report"]["counts"]["withdrawn"] == 1
    pilot.activate(again["run"])
    assert not routed_search("Decoder", root, pilot.wiki, "acs", 5)
    assert files(root / "data/atoms") == approved
    args = dict(project_root=root, wiki_root=pilot.wiki, memory_project="acs")
    assert not expand_hit(old.hit_id, **args).content
    assert "Decoder fix" in expand_hit(old.hit_id, as_of=day(2).isoformat(), **args).content


def test_restore_requires_matching_backup_and_expected_postimage(pilot):
    page = pilot.wiki / "Manual.md"
    original = page.read_bytes()
    run = pilot.prepare(["Decoder"])["run"]
    pilot.activate(run)
    page.write_bytes(b"post-activation")
    expected = hashlib.sha256(page.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        pilot.restore_wiki(page.name, expected, run)
    page.write_bytes(b"manual change")
    pilot.rollback()
    assert page.read_bytes() == b"manual change"
    with pytest.raises(ValueError, match="manual"):
        pilot.restore_wiki(page.name, expected, run)
    with pytest.raises(PermissionError):
        pilot.restore_wiki("../outside.md", expected, run)
    reviewed = hashlib.sha256(page.read_bytes()).hexdigest()
    pilot.restore_wiki(page.name, reviewed, run)
    assert page.read_bytes() == original
    assert (pilot.base / run / "displaced" / reviewed).read_bytes() == b"manual change"
    (pilot.base / run / "shadow/wiki/Manual.md").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="backup"):
        pilot.restore_wiki(page.name, hashlib.sha256(original).hexdigest(), run)


def test_unsafe_evidence_stops_reads_but_never_prevents_rollback(pilot):
    report = pilot.prepare(["Decoder"])
    pilot.activate(report["run"])
    (pilot.root / "data/exports/raw/codex/a.json").unlink()
    with pytest.raises(ValueError, match="evidence"):
        pilot.route()
    assert pilot.rollback()["phase"] == "rolled_back"
    blocked = pilot.prepare(["Decoder"])
    assert blocked["phase"] == "blocked"
    with pytest.raises(ValueError):
        pilot.activate(blocked["run"])


def test_isolated_stop_to_next_session_and_scoped_evidence(tmp_path, monkeypatch):
    """Real worker subprocess, synthetic app receipt, no external model or wiki publication."""
    from pathlib import Path
    import sqlite3

    from agent_context_substrate import codex_hook
    from agent_context_substrate.codex_worker import run_codex_worker
    from agent_context_substrate.session_start import find_recent_recovery_brief

    home, wiki, plugin = tmp_path / "home", tmp_path / "wiki", tmp_path / "plugin"
    for directory in (home / "sessions", wiki, plugin):
        directory.mkdir(parents=True)
    config = {
        "project_root": str(tmp_path),
        "codex_home": str(home),
        "wiki_root": str(wiki),
        "trigger_strategy": "hook-enqueue",
        "summary_mode": "heuristic",
        "wiki_auto_mode": "off",
        "worker_idle_grace_seconds": 0,
        "python_path_entries": [str(Path(__file__).resolve().parents[1] / "src")],
    }
    (plugin / "local_config.json").write_text(json.dumps(config), encoding="utf-8")
    session = "00000000-0000-4000-8000-000000000038"
    rollout = home / "sessions" / f"rollout-{session}.jsonl"
    messages = [("user_message", "Check the decoder."), ("agent_message", "The decoder output exists.")]
    rollout.write_text(
        "".join(
            json.dumps({"timestamp": "2026-01-01T00:00:00Z", "payload": {"type": kind, "message": content}}) + "\n"
            for kind, content in messages
        ),
        encoding="utf-8",
    )
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT)")
        db.execute("INSERT INTO threads VALUES (?, ?, ?)", (session, str(rollout), str(tmp_path)))
    db.close()
    monkeypatch.setattr(codex_hook, "_start_codex_worker", lambda **kwargs: None)
    receipt = {"hook_event_name": "Stop", "session_id": session, "cwd": str(tmp_path), "turn_id": "pilot"}
    assert codex_hook.run_codex_stop_finalize_hook(payload=receipt, plugin_root=plugin) == {"continue": True}
    assert run_codex_worker(plugin_root=plugin, max_jobs=1).completed_count == 1
    recovered = find_recent_recovery_brief(tmp_path, cwd=str(tmp_path), exclude_session_id="next")
    assert recovered and recovered.session_id == session
    spec = {
        "project_id": "pilot",
        "aliases": [str(tmp_path)],
        "tasks": [{"id": "task", "title": "Decoder", "episodes": ["output"]}],
        "episodes": [{"id": "output", "source": "codex", "session_id": session, "start": 1, "end": 2}],
    }
    import_memory(tmp_path, spec)
    baseline = files(wiki)
    manager = Migration(tmp_path, wiki, "pilot")
    ready = manager.prepare(["Decoder"])
    assert ready["report"]["counts"]["finalized"] == 1
    manager.activate(ready["run"])
    hit = routed_search("Decoder", tmp_path, wiki, "pilot", 5)[0]
    detail = expand_hit(hit.hit_id, project_root=tmp_path, wiki_root=wiki, memory_project="pilot")
    assert "The decoder output exists." in detail.content
    assert files(wiki) == baseline
    manager.rollback()
    recovered.brief_path.unlink()
    blocked = manager.prepare(["Decoder"])
    assert blocked["phase"] == "blocked"
    assert blocked["report"]["counts"]["missing_recovery"] == 1
