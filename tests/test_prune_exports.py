from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import gzip
import json
import os

import pytest

from agent_context_substrate import artifact_archive
from agent_context_substrate.artifact_archive import (
    apply_prune,
    archive_path_for,
    artifact_exists,
    plan_prune,
    read_artifact_text,
)
from agent_context_substrate.atom_sources import source_kind_for_refs
from agent_context_substrate.cli import main
from agent_context_substrate.integration import _completed_artifacts_exist
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.process_lock import InterProcessFileLock
from agent_context_substrate.retrieval_eval_pairs import first_user_request
from agent_context_substrate.session_start import read_session_cwd


NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def _write(path: Path, content: str, *, age_days: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")
    stamp = (NOW - timedelta(days=age_days)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _raw(session_id: str) -> str:
    return json.dumps(
        {
            "session": {"id": session_id, "cwd": "/work/한글"},
            "messages": [{"id": 1, "role": "user", "content": "이전 작업을 이어서 진행해줘 부탁해"}],
        },
        ensure_ascii=False,
        indent=2,
    )


@pytest.fixture
def paths(tmp_path: Path) -> HarnessPaths:
    return HarnessPaths(project_root=tmp_path / "acs", home_dir=tmp_path)


def test_prune_archives_only_old_raw_and_evidence(paths: HarnessPaths) -> None:
    old = _write(paths.exports_dir / "raw" / "claude" / "old.json", _raw("old"), age_days=40)
    evidence = _write(paths.exports_dir / "evidence" / "old" / "m.json", "{}", age_days=40)
    recent = _write(paths.exports_dir / "raw" / "codex" / "new.json", _raw("new"), age_days=5)
    packet = _write(paths.exports_dir / "context_packets" / "old.json", "{}", age_days=400)
    before = old.read_bytes()
    mtime = old.stat().st_mtime_ns

    result = apply_prune(paths, older_than_days=30, now=NOW)

    assert (result.archived, result.failed) == (2, [])
    assert not old.exists() and not evidence.exists()
    assert recent.is_file() and packet.is_file()
    assert gzip.decompress(archive_path_for(old).read_bytes()) == before
    assert archive_path_for(old).stat().st_mtime_ns == pytest.approx(mtime, abs=1000)
    assert plan_prune(paths, older_than_days=30, now=NOW).archive == []


def test_readers_accept_archived_raw_exports(paths: HarnessPaths) -> None:
    raw = _write(paths.exports_dir / "raw" / "claude" / "old.json", _raw("old"), age_days=40)
    refs = ["claude-session:old#messages=1"]
    expected = (read_session_cwd(raw), first_user_request(raw), source_kind_for_refs(paths=paths, refs=refs))
    assert expected == ("/work/한글", "이전 작업을 이어서 진행해줘 부탁해", "user")

    apply_prune(paths, older_than_days=30, now=NOW)

    assert not raw.exists()
    assert (read_session_cwd(raw), first_user_request(raw), source_kind_for_refs(paths=paths, refs=refs)) == expected

    # A re-finalized session writes a plain file, which wins over the older archive.
    raw.write_text('{"session": {"cwd": "/new"}}', encoding="utf-8")
    assert read_session_cwd(raw) == "/new"


def test_corrupt_archive_reads_as_missing(paths: HarnessPaths) -> None:
    raw = paths.exports_dir / "raw" / "claude" / "bad.json"
    raw.parent.mkdir(parents=True)
    archive_path_for(raw).write_bytes(gzip.compress(_raw("bad").encode())[:40])

    assert read_session_cwd(raw) == ""
    assert first_user_request(raw) == ""


def test_archived_exports_keep_a_session_finalized(paths: HarnessPaths) -> None:
    artifacts = {}
    for key, folder in (
        ("raw_export_path", "raw/claude"),
        ("summary_evidence_path", "evidence/s"),
        ("packet_json_path", "context_packets"),
        ("packet_markdown_path", "context_packets"),
        ("lint_json_path", "lint"),
        ("lint_markdown_path", "lint"),
        ("recovery_json_path", "recovery"),
    ):
        artifacts[key] = str(_write(paths.exports_dir / folder / f"{key}.json", "{}", age_days=40))

    assert apply_prune(paths, older_than_days=30, now=NOW).archived == 2
    assert _completed_artifacts_exist(artifacts, "s")

    archive_path_for(artifacts["raw_export_path"]).unlink()
    assert not _completed_artifacts_exist(artifacts, "s")


def test_original_is_kept_when_the_archive_does_not_verify(
    paths: HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _write(paths.exports_dir / "raw" / "claude" / "old.json", _raw("old"), age_days=40)
    monkeypatch.setattr(artifact_archive.gzip, "open", lambda path, mode: gzip.GzipFile(fileobj=_gz(b"other")))

    result = apply_prune(paths, older_than_days=30, now=NOW)

    assert result.archived == 0 and "does not match" in result.failed[0]["error"]
    assert read_artifact_text(raw) == _raw("old")
    assert [path.name for path in raw.parent.iterdir()] == ["old.json"]


def _gz(data: bytes):
    import io

    return io.BytesIO(gzip.compress(data))


def test_tmp_folders_are_opt_in_and_must_be_old(paths: HarnessPaths) -> None:
    old = _write(paths.exports_dir / "tmp-old" / "a.md", "x", age_days=40).parent
    active = _write(paths.exports_dir / "tmp-active" / "a.md", "x", age_days=40).parent
    _write(active / "b.md", "x", age_days=1)

    assert apply_prune(paths, older_than_days=30, now=NOW).tmp_dirs_removed == 0
    assert apply_prune(paths, older_than_days=30, include_tmp=True, now=NOW).tmp_dirs_removed == 1
    assert not old.exists() and active.is_dir()


def test_links_out_of_the_export_folder_are_never_followed(paths: HarnessPaths, tmp_path: Path) -> None:
    outside = _write(tmp_path / "outside" / "keep.json", "{}", age_days=400)
    (paths.exports_dir / "raw").mkdir(parents=True)
    try:
        (paths.exports_dir / "raw" / "link").symlink_to(outside.parent, target_is_directory=True)
        (paths.exports_dir / "tmp-link").symlink_to(outside.parent, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")

    result = apply_prune(paths, older_than_days=30, include_tmp=True, now=NOW)

    assert (result.archived, result.tmp_dirs_removed) == (0, 0)
    assert outside.is_file()


def test_command_previews_by_default_and_waits_for_finalize(
    paths: HarnessPaths, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _write(paths.exports_dir / "raw" / "claude" / "old.json", _raw("old"), age_days=4000)
    command = ["prune-exports", "--project-root", str(paths.project_root)]

    assert main(command) == 0
    assert "to_archive=1" in capsys.readouterr().out and raw.is_file()

    from agent_context_substrate.commands import prune_exports

    monkeypatch.setattr(
        prune_exports, "apply_prune", lambda paths, **kw: apply_prune(paths, lock_timeout_seconds=0, **kw)
    )
    with InterProcessFileLock(paths.index_dir / "codex_finalize.lock"):
        assert main([*command, "--yes"]) == 1
    assert raw.is_file()
    capsys.readouterr()

    assert main([*command, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["archived"] == 1
    assert not raw.exists() and artifact_exists(raw)
