"""Capture stable migration inputs without carrying over live writers or credentials."""

from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
from typing import Any, BinaryIO

from .claude_runtime_config import default_claude_config_path
from .process_lock import InterProcessFileLock
from .safe_paths import safe_artifact_stem


_DATA_STORES = {
    "atoms", "exports", "lint", "memory", "promotions", "wiki_compile",
    "wiki_decisions", "wiki_patches", "wiki_review",
}
_DATA_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".gz"}
_LEDGER = "data/index/session_ledger.json"
_LIFECYCLE = "data/atoms/lifecycle.jsonl"
_SETTINGS_NAMES = {
    "auth.json", "config.json", "config.toml", "config.yaml", "config.yml", "credentials.json",
    "local_config.json", "local_config.py", "settings.json", "settings.local.json", "secrets.json",
}
_PROJECT_SETTINGS = (
    "local_config.json", "local_config.py", "config.json", "config.toml", "data/settings.json",
    ".codex/config.toml", ".codex/hooks.json", ".claude/settings.json", ".claude/settings.local.json",
)
_WIKI_SETTINGS = ("_system/config.yaml", ".obsidian/app.json", ".obsidian/appearance.json")
_BLOCK_SIZE = 1024 * 1024


def _absolute(path: Path) -> Path:
    path = Path(path).expanduser().absolute()
    if ".." in path.parts:
        raise PermissionError("parent traversal in migration path")
    return path


def _project_id(project: str) -> str:
    is_reserved = getattr(ntpath, "isreserved", None)
    reserved = is_reserved(project) if is_reserved else PureWindowsPath(project).is_reserved()
    if (
        safe_artifact_stem(project, label="project id") != project
        or project.endswith(".")
        or reserved
    ):
        raise ValueError("unsafe project id")
    return project


def _plain(path: Path) -> os.stat_result | None:
    if ":" in path.name or "\\" in path.name:
        raise PermissionError("unsafe migration path name")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError(f"linked migration path: {path.name}")
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise PermissionError(f"nonregular or hard-linked migration file: {path.name}")
    return info


def _check_path(path: Path) -> os.stat_result | None:
    for parent in reversed(path.parents):
        info = _plain(parent)
        if info is None:
            return None
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError("migration path has a nondirectory parent")
    return _plain(path)


def _mkdir(path: Path) -> None:
    info = _check_path(path)
    if info is None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = _check_path(path)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise PermissionError("expected a migration directory")


def _file_stamp(info: os.stat_result | None) -> tuple[int, ...] | None:
    if info is None:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink


@contextmanager
def _reader(path: Path):
    original = _check_path(path)
    if original is None or not stat.S_ISREG(original.st_mode):
        raise ValueError(f"migration source unavailable: {path.name}")
    stamp = _file_stamp(original)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        if _file_stamp(os.fstat(file.fileno())) != stamp:
            raise ValueError(f"migration source changed during read: {path.name}")
        yield file
        current = _check_path(path)
        if (
            _file_stamp(os.fstat(file.fileno())) != stamp
            or _file_stamp(current) != stamp
            or current.st_ctime_ns != original.st_ctime_ns
        ):
            raise ValueError(f"migration source changed during read: {path.name}")


def _fingerprint(path: Path, output: BinaryIO | None = None) -> dict[str, Any]:
    digest = hashlib.sha256()
    size = 0
    with _reader(path) as file:
        while block := file.read(_BLOCK_SIZE):
            digest.update(block)
            size += len(block)
            if output is not None:
                output.write(block)
    return {"sha256": digest.hexdigest(), "size": size}


def _json_object(path: Path) -> dict:
    try:
        with _reader(path) as file:
            result = json.load(file)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return result if isinstance(result, dict) else {}


def _walk(path: Path, skip):
    info = _check_path(path)
    if info is None:
        return
    if stat.S_ISREG(info.st_mode):
        yield path
        return
    for child in sorted(path.iterdir()):
        if not skip(child):
            yield from _walk(child, skip)


def _transient(path: Path) -> bool:
    name = path.name.lower()
    return (
        name.startswith(".") or name.endswith((".lock", ".tmp", ".part", "-wal", "-shm", "-journal"))
        or name in {"__pycache__", "node_modules"}
    )


def _topic_report(path: Path) -> bool:
    return path.name.startswith("topic_map") and path.suffix in {".json", ".md"}


def _inputs(root: Path, wiki: Path):
    data = root / "data"
    for store in sorted(_DATA_STORES):
        for path in _walk(data / store, _transient):
            if path.suffix.lower() in _DATA_SUFFIXES and path.name.lower().removesuffix(".gz") not in _SETTINGS_NAMES:
                yield path.relative_to(root).as_posix(), path

    index = data / "index"
    index_info = _check_path(index)
    if index_info is not None:
        if not stat.S_ISDIR(index_info.st_mode):
            raise PermissionError("expected a migration index directory")
        for path in sorted(index.iterdir()):
            key = path.relative_to(root).as_posix()
            if key == _LEDGER or _topic_report(path):
                yield key, path

    for path in _walk(wiki, lambda path: path == data or _transient(path)):
        if path.suffix.lower() == ".md":
            yield "wiki/" + path.relative_to(wiki).as_posix(), path


def _settings(root: Path, wiki: Path) -> dict:
    paths = {f"project/{name}": root / name for name in _PROJECT_SETTINGS}
    paths.update({f"wiki/{name}": wiki / name for name in _WIKI_SETTINGS})
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    codex = codex_home / "plugins" / "agent-context-substrate" / "local_config.json"
    claude = Path(os.environ.get("ACS_CLAUDE_CONFIG") or default_claude_config_path())
    for name, location in (("codex", codex), ("claude", claude)):
        location = _absolute(location)
        if _check_path(location) is None:
            continue
        config = _json_object(location)
        owner = config.get("project_root")
        if isinstance(owner, str) and owner and _absolute(Path(owner)) == root:
            paths[f"installed/{name}"] = location
    return {name: _fingerprint(path)["sha256"] for name, path in paths.items() if _check_path(path) is not None}


def _index_version(path: Path, query: str) -> int | None:
    before = _check_path(path)
    if before is None or not stat.S_ISREG(before.st_mode):
        return None
    # Read metadata from the database file only. Immutable mode cannot create a
    # rollback journal or SHM file, and the database is never copied.
    uri = path.as_uri() + "?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute(query).fetchone()
        value = int(row[0]) if row is not None else None
    except (sqlite3.Error, ValueError, TypeError):
        value = None
    if _file_stamp(before) != _file_stamp(_check_path(path)):
        raise ValueError(f"migration index changed during read: {path.name}")
    return value


def _schema_value(value: object) -> str | int | None:
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value)):
        return value
    return None


def _inventory(root: Path, wiki: Path, project: str) -> tuple[dict, dict[str, Path]]:
    for directory in (root, wiki):
        info = _check_path(directory)
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise PermissionError("expected a migration source directory")
    if wiki.is_relative_to(root / "data"):
        raise PermissionError("wiki overlaps migration data")
    inputs = dict(_inputs(root, wiki))
    files = {name: _fingerprint(path) for name, path in inputs.items()}

    index = root / "data" / "index"
    indexes = {
        "search.sqlite": _index_version(index / "search.sqlite", "SELECT value FROM meta WHERE key='schema_version'"),
        "conversations.sqlite": _index_version(index / "conversations.sqlite", "PRAGMA user_version"),
    }
    for name, path in inputs.items():
        if name.startswith("data/index/") and _topic_report(path) and path.suffix == ".json":
            indexes[path.name] = _schema_value(_json_object(path).get("schema_version"))
    memory = index / "memory" / f"{project}.json"
    if _check_path(memory) is not None:
        graph = _json_object(memory).get("graph")
        indexes["memory"] = _schema_value(graph.get("schema_version")) if isinstance(graph, dict) else None

    registry = inputs.get(f"data/memory/{project}.json")
    versions = _json_object(registry).get("versions") if registry is not None else None
    latest = versions[-1] if isinstance(versions, list) and versions else None
    manifest = {
        "schema_version": 1,
        "project_id": project,
        "scope": "workspace artifacts and wiki markdown, including other registries and session exports",
        "source_roots_sha256": hashlib.sha256(json.dumps([str(root), str(wiki)]).encode()).hexdigest(),
        "files": files,
        "settings": _settings(root, wiki),
        "indexes": indexes,
        "ledger_revision": {
            "session_ledger_sha256": files.get(_LEDGER, {}).get("sha256"),
            "lifecycle_sha256": files.get(_LIFECYCLE, {}).get("sha256"),
            "project_revision": _schema_value(latest.get("revision")) if isinstance(latest, dict) else None,
        },
    }
    manifest["source_sha256"] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    return manifest, inputs


def inventory(root: Path, wiki: Path, project: str) -> dict:
    """Return deterministic source metadata without writing to the workspace."""
    manifest, _ = _inventory(_absolute(root), _absolute(wiki), _project_id(project))
    return manifest


def _staging_file(dest: Path) -> Path:
    staging = dest / ".staging"
    _mkdir(staging)
    path = staging / "part"
    if _check_path(path) is not None:
        path.unlink()
    return path


def _open_staging(path: Path) -> BinaryIO:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(path, flags, mode=0o600), "wb")


def _replace(temporary: Path, target: Path) -> None:
    _check_path(temporary)
    _check_path(target)
    os.replace(temporary, target)


def _write_checkpoint(dest: Path, checkpoint: Path, manifest: dict) -> None:
    temporary = _staging_file(dest)
    with _open_staging(temporary) as file:
        file.write(json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2).encode() + b"\n")
        file.flush()
        os.fsync(file.fileno())
    _replace(temporary, checkpoint)


def _shadow_files(dest: Path, inputs: dict, project: str, *, complete: bool) -> set[str]:
    """Validate every shadow node, and return the input files already copied."""
    seen = set()
    allowed = {".snapshot.lock", ".inventory.json", "manifest.json", ".staging/part"}
    if complete:
        allowed.update({
            "data/memory/.registry.lock", "data/atoms/.lifecycle.lock",
            "data/index/session_ledger.json.lock", f"data/index/memory/{project}.json",
            "data/index/search.sqlite", "data/index/search.sqlite-shm", "data/index/search.sqlite-wal",
        })
    for path in _walk(dest, lambda _: False):
        name = path.relative_to(dest).as_posix()
        if name in inputs:
            seen.add(name)
        elif name not in allowed:
            raise ValueError(f"unexpected shadow file: {name}")
    return seen


def snapshot(root: Path, wiki: Path, project: str, dest: Path) -> dict:
    """Copy sources into a new shadow or resume a matching interrupted snapshot."""
    root, wiki, dest = _absolute(root), _absolute(wiki), _absolute(dest)
    project = _project_id(project)
    area = root / "data" / "migrations" / project
    generation = dest.parent.name
    if dest != area / "shadow" and not (
        re.fullmatch(r"[0-9a-f]{32}", generation) and dest == area / generation / "shadow"
    ):
        raise PermissionError("shadow destination is outside its project migration area")
    if wiki.is_relative_to(dest) or wiki.is_relative_to(root / "data"):
        raise PermissionError("wiki overlaps migration data")
    _mkdir(dest)
    lock = dest / ".snapshot.lock"
    _check_path(lock)
    with InterProcessFileLock(lock):
        manifest, sources = _inventory(root, wiki, project)
        checkpoint, completed = dest / ".inventory.json", dest / "manifest.json"
        complete = _check_path(completed) is not None
        pending = _check_path(checkpoint) is not None
        if complete or pending:
            if _json_object(completed if complete else checkpoint) != manifest:
                raise ValueError("migration source drift since snapshot started")
        found = _shadow_files(dest, sources, project, complete=complete)
        if not complete and not pending:
            if found:
                raise ValueError("shadow files have no inventory checkpoint")
            _write_checkpoint(dest, checkpoint, manifest)

        for name, source in sources.items():
            target = dest / name
            expected = manifest["files"][name]
            if name in found:
                if _fingerprint(target) != expected:
                    raise ValueError(f"migration shadow drift: {name}")
                continue
            if complete:
                raise ValueError(f"missing shadow file: {name}")
            _mkdir(target.parent)
            temporary = _staging_file(dest)
            with _open_staging(temporary) as output:
                copied = _fingerprint(source, output)
                output.flush()
                os.fsync(output.fileno())
            if copied != expected:
                raise ValueError(f"migration source drift during copy: {name}")
            _replace(temporary, target)

        if not complete:
            _mkdir(dest / "data")
            _mkdir(dest / "wiki")
            if inventory(root, wiki, project) != manifest:
                raise ValueError("migration source drift during copy")
            _replace(checkpoint, completed)
        return manifest
