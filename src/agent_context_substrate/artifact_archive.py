"""Lossless compression of old exports, and readers that accept either form.

Raw session exports are the only lasting copy of a conversation once Codex or Claude
Code deletes its own transcript, so old ones are gzipped next to the original
(``<id>.json`` -> ``<id>.json.gz``), never dropped. Ledger rows keep the plain path:
readers go through this module, which falls back to the archive. A re-finalized
session writes the plain file again; that newer file wins over the old archive.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO
import gzip
import hashlib
import os
import shutil
import zlib

from .paths import HarnessPaths
from .process_lock import InterProcessFileLock


ARCHIVE_SUFFIX = ".gz"
# Export folders whose files are read rarely after finalize; the rest feed search and recovery.
ARCHIVABLE_FOLDERS = ("raw", "evidence")
ARCHIVE_READ_ERRORS = (OSError, EOFError, zlib.error, UnicodeDecodeError)
_CHUNK_BYTES = 1024 * 1024


def archive_path_for(path: Path | str) -> Path:
    path = Path(path)
    return path.with_name(path.name + ARCHIVE_SUFFIX)


def artifact_exists(path: Path | str) -> bool:
    return Path(path).is_file() or archive_path_for(path).is_file()


def open_artifact(path: Path | str) -> BinaryIO:
    """Open an export for reading, from its archive when the plain file is gone."""

    try:
        return Path(path).open("rb")
    except FileNotFoundError:
        archive = archive_path_for(path)
        if not archive.is_file():
            raise
        return gzip.open(archive, "rb")  # type: ignore[return-value]


def read_artifact_text(path: Path | str) -> str:
    with open_artifact(path) as handle:
        return handle.read().decode("utf-8")


def read_resolved_artifact_text(path: Path) -> str:
    """Read only the exact file authorized by the caller, without fallback."""
    opener = gzip.open if path.name.endswith(ARCHIVE_SUFFIX) else open
    with opener(path, "rb") as handle:
        return handle.read().decode("utf-8")


@dataclass
class PrunePlan:
    cutoff: datetime
    archive: list[Path] = field(default_factory=list)
    tmp_dirs: list[Path] = field(default_factory=list)


@dataclass
class PruneResult:
    archived: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    tmp_dirs_removed: int = 0
    failed: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def plan_prune(
    paths: HarnessPaths, *, older_than_days: float, include_tmp: bool = False, now: datetime | None = None
) -> PrunePlan:
    """Exports last written before the cutoff. ``tmp-*`` folders are smoke-test leftovers and are opt-in."""

    if older_than_days < 0:
        raise ValueError("older_than_days must not be negative")
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=older_than_days)
    limit = cutoff.timestamp()
    plan = PrunePlan(cutoff=cutoff)
    for folder in ARCHIVABLE_FOLDERS:
        for path in _regular_files(paths.exports_dir / folder):
            if path.suffix == ".json" and path.stat().st_mtime < limit:
                plan.archive.append(path)
    if include_tmp:
        for path in sorted(paths.exports_dir.glob("tmp-*")):
            if _is_real_dir(path) and all(item.stat().st_mtime < limit for item in _regular_files(path)):
                plan.tmp_dirs.append(path)
    return plan


def apply_prune(
    paths: HarnessPaths,
    *,
    older_than_days: float,
    include_tmp: bool = False,
    now: datetime | None = None,
    lock_timeout_seconds: float = 30.0,
) -> PruneResult:
    """Compress and remove under the finalize lock, so no session is being exported meanwhile."""

    result = PruneResult()
    lock_path = paths.index_dir / "codex_finalize.lock"
    with InterProcessFileLock(lock_path, timeout_seconds=lock_timeout_seconds):
        plan = plan_prune(paths, older_than_days=older_than_days, include_tmp=include_tmp, now=now)
        for path in plan.archive:
            try:
                before, after = _archive_file(path)
            except (*ARCHIVE_READ_ERRORS, ValueError) as exc:
                result.failed.append({"path": str(path), "error": f"{type(exc).__name__}: {exc}"})
                continue
            result.archived += 1
            result.bytes_before += before
            result.bytes_after += after
        for directory in plan.tmp_dirs:
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                result.failed.append({"path": str(directory), "error": f"{type(exc).__name__}: {exc}"})
                continue
            result.tmp_dirs_removed += 1
    return result


def _archive_file(path: Path) -> tuple[int, int]:
    """Gzip next to the original, read it back, and only then remove the original."""

    stat = path.stat()
    target = archive_path_for(path)
    temporary = target.with_name(f".{target.name}.tmp")
    try:
        digest = hashlib.sha256()
        with path.open("rb") as source, temporary.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed:
                for chunk in iter(lambda: source.read(_CHUNK_BYTES), b""):
                    digest.update(chunk)
                    packed.write(chunk)
            raw.flush()
            os.fsync(raw.fileno())
        check = hashlib.sha256()
        with gzip.open(temporary, "rb") as packed_back:
            for chunk in iter(lambda: packed_back.read(_CHUNK_BYTES), b""):
                check.update(chunk)
        if check.digest() != digest.digest():
            raise ValueError("archive does not match the original")
        os.utime(temporary, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    path.unlink()
    return stat.st_size, target.stat().st_size


def _is_real_dir(path: Path) -> bool:
    # A junction (Windows) is not a symlink but resolves elsewhere: never follow either.
    return path.is_dir() and not path.is_symlink() and path.resolve() == path.parent.resolve() / path.name


def _regular_files(directory: Path) -> Iterable[Path]:
    if not _is_real_dir(directory):
        return
    for path in sorted(directory.iterdir()):
        if path.is_symlink():
            continue
        if path.is_dir():
            yield from _regular_files(path)
        elif path.is_file():
            yield path
