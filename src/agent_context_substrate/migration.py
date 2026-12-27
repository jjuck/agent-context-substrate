"""Project pilot: stage isolated evidence, review a comparison, atomically switch reads."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from .atom_lifecycle import compute_atom_state
from .derived_indexes import _atomic_write
from .memory_pointers import memory_index
from .migration_compare import compare, validate
from .migration_snapshot import _absolute, _check_path, _project_id, inventory, snapshot
from .paths import HarnessPaths
from .process_lock import InterProcessFileLock, shared_wiki_writer_lock_path
from .safe_paths import is_safe_wiki_page_path
from .ui_safe import check


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _save(path: Path, obj: dict) -> None:
    _atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Migration:
    """The pointer is the only switch. No live database, hook, or wiki is replaced at cutover."""

    def __init__(self, root: Path, wiki: Path, project: str):
        self.root, self.wiki = _absolute(root), _absolute(wiki)
        self.project = _project_id(project)
        _check_path(self.root)
        self.base = check(self.root / "data/migrations" / self.project, self.root)
        self.pointer = check(self.base / "state.json", self.root)
        self.lock = InterProcessFileLock(check(self.base / ".lock", self.root))
        _check_path(self.pointer)
        _check_path(self.base / ".lock")

    def status(self) -> dict:
        if not self.pointer.exists():
            return {"phase": "legacy", "project": self.project}
        state = json.loads(self.pointer.read_text(encoding="utf-8"))
        if (
            state.get("schema_version") != 1
            or state.get("project") != self.project
            or state.get("phase") not in {"building", "ready", "blocked", "active", "rolled_back"}
            or not re.fullmatch("[0-9a-f]{32}", state.get("run", ""))
        ):
            raise ValueError("invalid project rollout state")
        return state

    def _shadow(self, state: dict) -> Path:
        return check(self.base / state["run"] / "shadow", self.root)

    def _binding(self) -> str:
        return _digest([str(self.root), str(self.wiki), self.project])

    def _manifest(self, state: dict) -> dict:
        if self._binding() != state["binding"]:
            raise ValueError("project or wiki root changed")
        path = check(self._shadow(state) / "manifest.json", self.root)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if _digest(manifest) != state["manifest_sha256"]:
            raise ValueError("snapshot manifest changed")
        return manifest

    def prepare(self, queries: list[str], *, restart: bool = False) -> dict:
        if not isinstance(queries, list) or not queries or not all(isinstance(q, str) and q.strip() for q in queries):
            raise ValueError("provide a JSON array of nonempty queries")
        with self.lock:
            state = self.status()
            if state["phase"] == "active":
                raise ValueError("roll back before preparing a new comparison")
            if state["phase"] == "building" and not restart:
                if state["binding"] != self._binding() or state["queries_sha256"] != _digest(queries):
                    raise ValueError("resume requires the original roots and queries, or --restart")
            else:
                state = dict(
                    schema_version=1,
                    phase="building",
                    project=self.project,
                    run=uuid4().hex,
                    binding=self._binding(),
                    queries_sha256=_digest(queries),
                )
                _save(self.pointer, state)
            shadow = self._shadow(state)
            manifest = snapshot(self.root, self.wiki, self.project, shadow)
            report = compare(shadow, self.project, queries)
            if inventory(self.root, self.wiki, self.project) != manifest:
                raise ValueError("source changed during comparison; prepare again with --restart")
            state.update(
                phase="ready" if report["safe"] else "blocked",
                report=report,
                manifest_sha256=_digest(manifest),
                file_count=len(manifest["files"]),
            )
            _save(shadow.parent / "comparison.json", state)
            _save(self.pointer, state)
            return state

    def activate(self, reviewed_run: str) -> dict:
        with self.lock:
            state = self.status()
            if state["phase"] != "ready" or state["run"] != reviewed_run:
                raise ValueError("a matching reviewed ready run is required")
            manifest = self._manifest(state)
            shadow = self._shadow(state)
            record = check(shadow.parent / "comparison.json", self.root)
            if json.loads(record.read_text(encoding="utf-8")) != state or not state["report"]["safe"]:
                raise ValueError("comparison record mismatch")
            if not validate(self.root, self.project)["safe"]:
                raise ValueError("live evidence validation failed")
            if inventory(self.root, self.wiki, self.project) != manifest:
                raise ValueError("live inputs changed; prepare a new comparison")
            if snapshot(self.root, self.wiki, self.project, shadow) != manifest:
                raise ValueError("snapshot changed; prepare a new comparison")
            state.update(
                phase="active", registry_sha256=manifest["files"][f"data/memory/{self.project}.json"]["sha256"]
            )
            _save(self.pointer, state)
            return state

    def _registry_digest(self) -> str:
        path = check(self.root / "data/memory" / f"{self.project}.json", self.root)
        return _sha(path.read_bytes())

    def route(self) -> str:
        state = self.status()
        _check_path(self.wiki)
        if not validate(self.root, self.project)["safe"]:
            raise ValueError("unsafe project evidence; routing stopped")
        if state["phase"] != "active":
            return "legacy"
        if self._binding() != state["binding"] or self._registry_digest() != state["registry_sha256"]:
            raise ValueError("unreviewed project change; roll back and prepare again")
        return "scoped"

    def rollback(self) -> dict:
        # Never depend on the shadow, live ledger or wiki being readable to disable the pilot.
        with self.lock:
            state = self.status()
            if state["phase"] not in ("legacy", "rolled_back"):
                state.update(phase="rolled_back")
                _save(self.pointer, state)
            return state

    def replay(self) -> dict:
        """Re-fold the current ledger, never a snapshot of pre-cutover approvals."""
        with self.lock:
            audit = validate(self.root, self.project)
            if not audit["safe"]:
                raise ValueError("repair invalid evidence before replay")
            paths = HarnessPaths(project_root=self.root, wiki_root=self.wiki)
            ledger = compute_atom_state(paths)
            _check_path(self.root / "data/index/memory" / f"{self.project}.json")
            _check_path(self.root / "data/memory/.registry.lock")
            graph = memory_index(self.root, self.project, rebuild=True)
            return dict(
                project=self.project,
                revision=graph["revision"],
                events=len(ledger.event_status),
                approved=list(ledger.event_status.values()).count("approved"),
                counts=audit["counts"],
            )

    def restore_wiki(self, page: str, expected_sha256: str, run: str) -> dict:
        """Explicit per-file recovery. Keep the displaced bytes even after a successful restore."""
        expected_sha256 = expected_sha256.lower()
        _check_path(self.wiki)
        with self.lock, InterProcessFileLock(shared_wiki_writer_lock_path(self.wiki)):
            state = self.status()
            if state["phase"] != "rolled_back" or state["run"] != run or "manifest_sha256" not in state:
                raise ValueError("restore requires a rolled-back snapshot and matching run")
            manifest = self._manifest(state)
            target = check(self.wiki / page, self.wiki)
            _check_path(target)
            if Path(page).is_absolute() or not is_safe_wiki_page_path(target, self.wiki):
                raise ValueError("invalid wiki page")
            key = "wiki/" + target.relative_to(self.wiki).as_posix()
            shadow = self._shadow(state)
            backup = check(shadow / key, self.root).read_bytes()
            if _sha(backup) != manifest["files"][key]["sha256"]:
                raise ValueError("wiki backup fingerprint mismatch")
            current = target.read_bytes()
            if _sha(current) != expected_sha256:
                raise ValueError("wiki changed; preserve manual edits and review the difference")
            saved = check(shadow.parent / "displaced" / expected_sha256, self.root)
            saved.parent.mkdir(parents=True, exist_ok=True)
            if not saved.exists():
                with saved.open("xb") as handle:
                    handle.write(current)
            if saved.read_bytes() != current:
                raise ValueError("failed to preserve current page")
            fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".acs-restore-")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(backup)
                if target.read_bytes() != current:
                    raise ValueError("wiki changed while restoring")
                os.replace(temporary, target)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return {"restored_sha256": _sha(backup), "displaced_sha256": expected_sha256}
