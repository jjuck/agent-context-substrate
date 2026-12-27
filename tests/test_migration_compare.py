from dataclasses import replace
import json
from pathlib import Path

import pytest

from agent_context_substrate import migration_compare
from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.memory_pointers import import_memory
from agent_context_substrate.paths import HarnessPaths


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


@pytest.fixture
def seeded(tmp_path):
    atoms = tmp_path / "data/atoms/claims.jsonl"
    _write(atoms, {"atom_id": "private-claim", "session_id": "private-session", "text": "internal-migration",
                   "evidence_message_ids": [1]})
    raw = tmp_path / "data/exports/raw/codex/private-session.json"
    workspace = tmp_path / "workspace"
    export = {
        "session": {"id": "private-session", "source": "codex", "cwd": str(workspace)},
        "messages": [{"id": 1, "role": "user", "content": "internal-migration secret-message"}],
    }
    _write(raw, export)
    spec = {
        "project_id": "pilot",
        "aliases": [str(workspace)],
        "tasks": [{"id": "private-task", "title": "secret-title", "episodes": ["private-episode"]}],
        "episodes": [{"id": "private-episode", "session_id": "private-session", "source": "codex",
                      "start": 1, "end": 1, "atoms": ["claim:private-claim"]}],
    }
    import_memory(tmp_path, spec)
    _write(tmp_path / "wiki/foreign.md", {"body": "internal-migration foreign-wiki"})
    return raw, export, atoms, spec


def test_shadow_compares_lexical_routes_and_redacts_report(tmp_path, seeded):
    path = tmp_path / "data/index/memory/pilot.json"
    path.unlink()
    assert migration_compare.validate(tmp_path, "pilot")["safe"]
    assert not path.exists()
    report = migration_compare.compare(tmp_path, "pilot", ["internal-migration", "no-result"])
    assert report["safe"], report["diagnostics"]
    assert report["counts"]["completed"] == report["counts"]["indexed"] == 1
    assert path.is_file()
    first, second = report["comparisons"]
    assert first["unscoped_hit_count"] == 2
    assert first["common_hit_count"] == 1
    assert len(first["legacy_hit_ids"]) == len(first["scoped_hit_ids"]) == 1
    assert second["unscoped_hit_count"] == second["common_hit_count"] == 0
    for term in ("internal-migration", "secret-message", "secret-title", "foreign-wiki", str(tmp_path),
                 "private-episode", "private-session", "private-claim", "no-result"):
        assert term not in json.dumps(report)


def test_missing_changed_and_wrong_workspace_block_validation(tmp_path, seeded):
    raw, export, _, _ = seeded
    raw.unlink()
    report = migration_compare.validate(tmp_path, "pilot")
    assert not report["safe"] and report["counts"]["missing"] == 1
    export["messages"][0]["content"] = "changed"
    _write(raw, export)
    report = migration_compare.validate(tmp_path, "pilot")
    assert not report["safe"] and report["diagnostics"][0]["code"] == "changed"
    export["session"]["cwd"] = str(tmp_path / "foreign")
    _write(raw, export)
    report = migration_compare.validate(tmp_path, "pilot")
    assert not report["safe"] and report["diagnostics"][0]["code"] == "restricted"
    assert not migration_compare.validate(tmp_path, "another-pilot")["safe"]


def test_duplicate_ids_and_repeated_evidence_are_reconciled(tmp_path, seeded):
    _, _, atoms, spec = seeded
    spec["base_revision"] = 1
    spec["episodes"].append(dict(spec["episodes"][0], id="same-source"))
    spec["tasks"][0]["episodes"].append("same-source")
    import_memory(tmp_path, spec)
    result = migration_compare.validate(tmp_path, "pilot")
    assert not result["safe"] and result["counts"]["duplicate_evidence"] == 2
    atoms.write_text(atoms.read_text(encoding="utf-8") * 2, encoding="utf-8")
    result = migration_compare.validate(tmp_path, "pilot")
    assert not result["safe"] and result["counts"]["duplicate_ids"] == 1


def test_approved_withdrawal_is_blocked_in_both_routes(tmp_path, seeded):
    paths = HarnessPaths(project_root=tmp_path)
    event, _ = propose_atom_revision(
        paths=paths, kind="retract", target="private-claim", reason="incorrect",
        evidence_refs=["codex-thread:private-session#messages=1"], event_time="2025-01-01T00:00:00Z",
    )
    review_atom_revision(paths=paths, event_id=event.event_id, decision="approved")
    report = migration_compare.compare(tmp_path, "pilot", ["internal-migration"])
    assert report["safe"], report["diagnostics"]
    assert report["counts"]["withdrawn"] == 1
    assert not report["comparisons"][0]["legacy_hit_ids"]
    assert not report["comparisons"][0]["scoped_hit_ids"]


def test_linked_lifecycle_input_is_rejected(tmp_path, seeded):
    external = tmp_path / "redirected"
    external.write_text("", encoding="utf-8")
    ledger = tmp_path / "data/atoms/lifecycle.jsonl"
    try:
        ledger.symlink_to(external)
    except OSError:
        try:
            ledger.hardlink_to(external)
        except OSError:
            pytest.skip("Cannot create file links in this environment")
    report = migration_compare.validate(tmp_path, "pilot")
    assert not report["safe"]
    assert report["diagnostics"] == [{"code": "unsafe_evidence_path"}]


def test_mixed_scoped_search_provenance_blocks_comparison(tmp_path, seeded, monkeypatch):
    original = migration_compare.search_knowledge

    def with_foreign_ref(*args, **kwargs):
        hits = original(*args, **kwargs)
        if kwargs.get("memory_project") and hits:
            hit = hits[0]
            return [replace(hit, provenance=[*hit.provenance, "claim:foreign-ref"])]
        return hits

    monkeypatch.setattr(migration_compare, "search_knowledge", with_foreign_ref)
    report = migration_compare.compare(tmp_path, "pilot", ["internal-migration"])
    assert not report["safe"]
    assert report["diagnostics"][0]["code"] == "invalid_search_evidence"
    assert "foreign-ref" not in json.dumps(report)
