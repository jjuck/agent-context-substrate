from __future__ import annotations

from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess

import pytest

from agent_context_substrate import migration_snapshot
from agent_context_substrate.migration_snapshot import inventory, snapshot
from agent_context_substrate.retrieval import search_knowledge


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    return path


@pytest.fixture
def project(tmp_path, monkeypatch):
    # The suite must not read or depend on installed ACS settings.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("ACS_CLAUDE_CONFIG", str(tmp_path / "claude-config.json"))
    root = tmp_path / "project"
    wiki = root / "vault"
    destination = root / "data/migrations/example" / ("1" * 32) / "shadow"
    wiki.mkdir(parents=True)
    return root, wiki, destination


def test_shadow_copies_source_evidence_and_only_fingerprints_settings(project):
    root, wiki, dest = project
    source = gzip.compress(b'{"session": {"id": "x"}, "messages": [{"id": 7}]}')
    artifacts = {
        "data/exports/raw/codex/x.json.gz": source,
        "data/index/session_ledger.json": "{}",
        "data/index/topic_map.json": '{"schema_version":"topic-map-v4","nodes":[],"edges":[]}',
        "data/atoms/lifecycle.jsonl": '{"record":"review","event_id":"a"}\n',
        "data/memory/example.json": '{"project_id":"example","schema_version":1,"versions":[{"revision":7}]}',
        "data/memory/other.json": '{"project_id":"other","schema_version":1,"versions":[]}',
        "data/promotions/review.json": '{"status":"approved"}',
        "data/wiki_patches/applied.jsonl": '{"page":"Example.md"}\n',
    }
    for name, content in artifacts.items():
        _write(root / name, content)
    _write(wiki / "Example.md", "# Example\n\nDurable keyword zulan.\n")
    _write(wiki / "_system/config.yaml", "secret: private-value")
    _write(root / "data/settings.json", '{"token":"private-value"}')
    _write(root / "data/exports/raw/credentials.json.gz", gzip.compress(b"private-value"))
    _write(root / "data/index/codex_jobs.sqlite3", b"do not copy")
    _write(root / "data/index/search.sqlite-wal", b"do not copy")
    _write(root / "data/index/session_ledger.json.lock", b"do not copy")
    _write(root / "data/migrations/history/ignore.md", b"do not copy")
    _write(root / "data/cache/query_expansions.json", b"do not copy")
    _write(root / "data/exports/raw/.write.tmp", b"do not copy")
    installed = Path(os.environ["CODEX_HOME"]) / "plugins/agent-context-substrate/local_config.json"
    _write(installed, json.dumps({"project_root": str(root), "credential": "private-value"}))
    with closing(sqlite3.connect(root / "data/index/search.sqlite")) as db:
        db.executescript("CREATE TABLE meta (key, value); INSERT INTO meta VALUES ('schema_version', '3');")

    before = inventory(root, wiki, "example")
    assert not dest.exists()
    manifest = snapshot(root, wiki, "example", dest)
    assert manifest == before == inventory(root, wiki, "example")
    assert manifest["files"].keys() == artifacts.keys() | {"wiki/Example.md"}
    assert manifest["indexes"] == {"search.sqlite": 3, "conversations.sqlite": None, "topic_map.json": "topic-map-v4"}
    assert manifest["ledger_revision"]["project_revision"] == 7
    assert manifest["ledger_revision"]["lifecycle_sha256"] == hashlib.sha256(
        artifacts["data/atoms/lifecycle.jsonl"].encode()
    ).hexdigest()
    assert set(manifest["settings"]) == {"project/data/settings.json", "wiki/_system/config.yaml", "installed/codex"}
    assert len(manifest["settings"]["installed/codex"]) == 64
    raw_manifest = (dest / "manifest.json").read_text(encoding="utf-8")
    assert "private-value" not in raw_manifest
    assert str(root) not in raw_manifest
    assert not (dest / ".inventory.json").exists()
    for name in manifest["files"]:
        path = wiki / "Example.md" if name.startswith("wiki/") else root / name
        assert (dest / name).read_bytes() == path.read_bytes()
    shadow_results = search_knowledge("zulan", project_root=dest, wiki_root=dest / "wiki", backend="lexical")
    live_results = search_knowledge("zulan", project_root=root, wiki_root=wiki, backend="lexical")
    assert [hit.hit_id for hit in shadow_results] == [hit.hit_id for hit in live_results]


def test_interrupted_shadow_resumes_without_replacing_correct_files(project, monkeypatch):
    root, wiki, dest = project
    _write(root / "data/exports/share.json", "{}")
    _write(wiki / "Example.md", "# Example")
    replace = migration_snapshot._replace

    def interrupt(temporary, target):
        if target == dest / "wiki/Example.md":
            raise InterruptedError("interrupted after copying earlier artifact")
        replace(temporary, target)

    monkeypatch.setattr(migration_snapshot, "_replace", interrupt)
    with pytest.raises(InterruptedError):
        snapshot(root, wiki, "example", dest)
    assert (dest / ".inventory.json").is_file()
    assert not (dest / "manifest.json").exists()
    copied = dest / "data/exports/share.json"
    ostime = 1900000000000000000
    os.utime(copied, ns=(ostime, ostime))
    copied_mtime = copied.stat().st_mtime_ns

    monkeypatch.setattr(migration_snapshot, "_replace", replace)
    assert snapshot(root, wiki, "example", dest) == inventory(root, wiki, "example")
    assert copied.stat().st_mtime_ns == copied_mtime
    assert (dest / "wiki/Example.md").read_bytes() == b"# Example"
    _write(dest / "data/index/memory/example.json", '{"generated":true}')
    _write(dest / "data/memory/.registry.lock", b"\0")
    assert snapshot(root, wiki, "example", dest) == inventory(root, wiki, "example")


def test_shadow_refuses_source_or_copy_drift(project):
    root, wiki, dest = project
    original = _write(wiki / "Example.md", "# Example")
    original_stat = original.stat()
    snapshot(root, wiki, "example", dest)
    _write(original, "# Changed")
    os.utime(original, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    with pytest.raises(ValueError, match="source drift"):
        snapshot(root, wiki, "example", dest)
    original.write_bytes(b"# Example")
    _write(dest / "wiki/Example.md", "# Tampered")
    with pytest.raises(ValueError, match="shadow drift"):
        snapshot(root, wiki, "example", dest)
    (dest / "wiki/Example.md").unlink()
    with pytest.raises(ValueError, match="missing shadow file"):
        snapshot(root, wiki, "example", dest)


def test_source_change_before_completion_keeps_shadow_pending(project, monkeypatch):
    root, wiki, dest = project
    path = _write(wiki / "Example.md", "# Example")
    replace = migration_snapshot._replace

    def change_source(temporary, target):
        replace(temporary, target)
        if target == dest / "wiki/Example.md":
            path.write_bytes(b"# Changed")

    monkeypatch.setattr(migration_snapshot, "_replace", change_source)
    with pytest.raises(ValueError, match="source drift"):
        snapshot(root, wiki, "example", dest)
    assert (dest / ".inventory.json").is_file()
    assert not (dest / "manifest.json").exists()
    with pytest.raises(ValueError, match="source drift"):
        snapshot(root, wiki, "example", dest)


def test_shadow_rejects_links_and_destinations_outside_migration_area(project, tmp_path):
    root, wiki, dest = project
    target = _write(tmp_path / "outside/private.md", "private")
    with pytest.raises(PermissionError, match="outside"):
        snapshot(root, wiki, "example", tmp_path / "shadow")
    os.link(target, wiki / "linked.md")
    with pytest.raises(PermissionError, match="hard-linked"):
        inventory(root, wiki, "example")
    (wiki / "linked.md").unlink()
    dest.parent.parent.mkdir(parents=True)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(dest.parent), str(target.parent)], check=True,
                       capture_output=True)
    else:
        dest.parent.symlink_to(target.parent, target_is_directory=True)
    with pytest.raises(PermissionError, match="linked migration path"):
        snapshot(root, wiki, "example", dest)
    assert not (target.parent / "shadow").exists()


def test_wiki_at_workspace_root_never_recurses_into_migrations(project):
    root, _, dest = project
    _write(root / "release-notes.md", "retained")
    _write(root / "data/migrations/old/shadow/wiki/old.md", "excluded")
    manifest = snapshot(root, root, "example", dest)
    assert set(manifest["files"]) == {"wiki/release-notes.md"}
    assert inventory(root, root, "example") == manifest


def test_workspace_wiki_never_searches_retired_snapshot(project):
    root, _, dest = project
    page = _write(root / "Release.md", "retiredmarker")
    snapshot(root, root, "example", dest)
    page.write_text("replacement", encoding="utf-8")
    assert not search_knowledge("retiredmarker", project_root=root, wiki_root=root, backend="lexical")
