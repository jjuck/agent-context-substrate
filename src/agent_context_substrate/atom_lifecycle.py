"""Reviewed revision ledger for claim/decision atoms and its deterministic current-state fold.

The ledger (``data/atoms/lifecycle.jsonl``) is append-only: proposals and reviews are
records, never edits. ``data/atoms/state.json`` is a rebuildable projection. Extracted
atom JSONL and raw sessions are never modified.

Rules (issue #10):
- a proposal needs at least one evidence reference and is idempotent by content hash;
- nothing is applied without an explicit approval, and approvals apply in review order;
- an approval whose ``base_revision`` no longer matches the target is a ``conflict``;
- an approval whose evidence is older than what the target already reflects is ``stale``;
- a decision can only be revised on user- or tool-backed evidence unless forced.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import hashlib
import json
import os

from .atom_sources import source_kind_for_refs
from .atoms import (
    SOURCE_KIND_TOOL,
    SOURCE_KIND_USER,
    atom_content_key,
)
from .paths import HarnessPaths
from .process_lock import InterProcessFileLock

EVENT_KINDS = ("revise", "retract", "tombstone")
REVIEW_DECISIONS = ("approved", "rejected")
# Applied-event outcome; "proposed" means not reviewed yet.
EVENT_STATUSES = ("proposed", "approved", "rejected", "conflict", "stale")
ATOM_STATUSES = ("active", "superseded", "retracted", "tombstoned")
# Statuses hidden from default retrieval and new promotions.
INACTIVE_ATOM_STATUSES = frozenset({"superseded", "retracted", "tombstoned"})
REVISABLE_ATOM_FILES = {"claim": "claims.jsonl", "decision": "decisions.jsonl"}
STATE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class AtomRevisionEvent:
    event_id: str
    kind: str
    target_key: str
    target_kind: str
    base_revision: int
    evidence_refs: list[str]
    source_kind: str
    event_time: str
    ingested_at: str
    reason: str
    new_key: str = ""
    new_text: str = ""
    # Snapshot of the target at proposal time, so replaying an approved event still works
    # after re-extraction drops or rewords the original atom rows.
    target_text: str = ""
    target_atom_ids: list[str] = field(default_factory=list)

    def to_record(self) -> dict[str, Any]:
        return {"record": "proposal", **asdict(self)}

    @classmethod
    def from_record(cls, payload: dict[str, Any]) -> "AtomRevisionEvent":
        return cls(
            event_id=str(payload["event_id"]),
            kind=str(payload["kind"]),
            target_key=str(payload["target_key"]),
            target_kind=str(payload["target_kind"]),
            base_revision=int(payload["base_revision"]),
            evidence_refs=[str(ref) for ref in payload.get("evidence_refs", [])],
            source_kind=str(payload.get("source_kind") or "unknown"),
            event_time=str(payload["event_time"]),
            ingested_at=str(payload.get("ingested_at") or ""),
            reason=str(payload.get("reason") or ""),
            new_key=str(payload.get("new_key") or ""),
            new_text=str(payload.get("new_text") or ""),
            target_text=str(payload.get("target_text") or ""),
            target_atom_ids=[str(item) for item in payload.get("target_atom_ids", []) or []],
        )


@dataclass
class AtomStateEntry:
    content_key: str
    kind: str
    text: str
    status: str = "active"
    revision: int = 0
    atom_ids: list[str] = field(default_factory=list)
    supersedes: list[str] = field(default_factory=list)
    superseded_by: str = ""
    last_event_time: str = ""
    events: list[str] = field(default_factory=list)
    # First approved revise that named this statement as its replacement.
    introduced_by: str = ""

    def node_ids(self) -> list[str]:
        """Graph nodes for this statement: extracted atoms, or the synthetic revision node."""

        if self.atom_ids:
            return [f"{self.kind}:{atom_id}" for atom_id in self.atom_ids]
        if self.introduced_by:
            return [revision_node_id(self.kind, self.introduced_by)]
        return []

    def ref_ids(self) -> list[str]:
        """Every ref this statement may appear under, for lifecycle filtering.

        Includes the synthetic revision node even after an atom with the same content
        was extracted, because topic maps built earlier still contain that node.
        """

        refs = self.node_ids()
        if self.introduced_by:
            alias = revision_node_id(self.kind, self.introduced_by)
            if alias not in refs:
                refs.append(alias)
        return refs


def revision_node_id(kind: str, event_id: str) -> str:
    return f"{kind}-revision:{event_id}"


@dataclass(frozen=True)
class AtomLifecycleState:
    atoms: dict[str, AtomStateEntry]
    event_status: dict[str, str]
    events: dict[str, AtomRevisionEvent]
    # Approvals recorded with --allow-weak-evidence (decision revised on assistant/unknown evidence).
    weak_approvals: frozenset[str] = frozenset()

    def status_of(self, content_key: str) -> str:
        entry = self.atoms.get(content_key)
        return entry.status if entry else "active"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "atoms": {key: asdict(entry) for key, entry in sorted(self.atoms.items())},
            "events": {
                event_id: {**asdict(event), "status": self.event_status[event_id]}
                for event_id, event in self.events.items()
            },
        }


def lifecycle_ledger_path(paths: HarnessPaths) -> Path:
    return paths.project_root / "data" / "atoms" / "lifecycle.jsonl"


def lifecycle_state_path(paths: HarnessPaths) -> Path:
    return paths.project_root / "data" / "atoms" / "state.json"


def _lock(paths: HarnessPaths) -> InterProcessFileLock:
    return InterProcessFileLock(paths.project_root / "data" / "atoms" / ".lifecycle.lock", timeout_seconds=30)


def load_revisable_atoms(paths: HarnessPaths) -> dict[str, AtomStateEntry]:
    """Current extracted claim/decision atoms keyed by content_key (one entry per meaning)."""

    entries: dict[str, AtomStateEntry] = {}
    atom_dir = paths.project_root / "data" / "atoms"
    for kind, filename in REVISABLE_ATOM_FILES.items():
        for payload in _read_jsonl(atom_dir / filename):
            text = str(payload.get("text") or "")
            atom_id = str(payload.get("atom_id") or "")
            if not text or not atom_id:
                continue
            # Legacy rows predate content_key; derive it the same way extraction does.
            key = str(payload.get("content_key") or atom_content_key(kind, text))
            entry = entries.setdefault(key, AtomStateEntry(content_key=key, kind=kind, text=text))
            if atom_id not in entry.atom_ids:
                entry.atom_ids.append(atom_id)
    return entries


def load_lifecycle_records(paths: HarnessPaths) -> list[dict[str, Any]]:
    return _read_jsonl(lifecycle_ledger_path(paths))


def fold_lifecycle(
    base_atoms: dict[str, AtomStateEntry],
    records: list[dict[str, Any]],
    *,
    as_of: str | None = None,
) -> AtomLifecycleState:
    """Deterministically replay reviews (in ledger order) over the extracted atoms.

    ``as_of`` replays only reviews recorded at or before that time (point-in-time view).
    """

    cutoff = _parse_time(_normalize_time(as_of)) if as_of else None

    atoms = {
        key: AtomStateEntry(**{**asdict(entry), "atom_ids": list(entry.atom_ids)}) for key, entry in base_atoms.items()
    }
    events: dict[str, AtomRevisionEvent] = {}
    event_status: dict[str, str] = {}
    weak_approvals: set[str] = set()
    for record in records:
        record_type = record.get("record")
        if record_type == "proposal":
            event = AtomRevisionEvent.from_record(record)
            if event.event_id not in events:
                events[event.event_id] = event
                event_status[event.event_id] = "proposed"
            continue
        if record_type != "review":
            continue
        if cutoff is not None and _parse_time(str(record.get("reviewed_at") or "")) > cutoff:
            continue
        event_id = str(record.get("event_id") or "")
        if event_status.get(event_id) != "proposed":
            continue  # unknown event or already final
        if record.get("decision") == "rejected":
            event_status[event_id] = "rejected"
            continue
        event = events[event_id]
        if event.target_key not in atoms:
            # The extraction that produced the target was regenerated; a reviewed approval
            # must not be undone by that, so restore the target from the proposal snapshot.
            # Atom ids re-used by the new extraction belong to that statement now.
            live_ids = {atom_id for entry in atoms.values() for atom_id in entry.atom_ids}
            atoms[event.target_key] = AtomStateEntry(
                content_key=event.target_key,
                kind=event.target_kind,
                text=event.target_text,
                atom_ids=[atom_id for atom_id in event.target_atom_ids if atom_id not in live_ids],
            )
        event_status[event_id] = _apply(atoms, event)
        if record.get("forced_weak_evidence"):
            weak_approvals.add(event_id)
    return AtomLifecycleState(
        atoms=atoms, event_status=event_status, events=events, weak_approvals=frozenset(weak_approvals)
    )


def _apply(atoms: dict[str, AtomStateEntry], event: AtomRevisionEvent) -> str:
    target = atoms.get(event.target_key)
    if target is None:
        return "conflict"
    if event.base_revision != target.revision:
        return "conflict"
    if target.last_event_time and _parse_time(event.event_time) < _parse_time(target.last_event_time):
        return "stale"
    if event.kind == "revise":
        existing = atoms.get(event.new_key)
        if (
            existing is not None
            and existing.status in INACTIVE_ATOM_STATUSES
            and existing.last_event_time
            and _parse_time(event.event_time) < _parse_time(existing.last_event_time)
        ):
            # Older evidence must not resurrect a statement retired by a newer event.
            return "stale"
    target.revision += 1
    target.last_event_time = event.event_time
    target.events.append(event.event_id)
    if event.kind == "revise":
        target.status = "superseded"
        target.superseded_by = event.new_key
        successor = atoms.get(event.new_key)
        if successor is None:
            successor = atoms[event.new_key] = AtomStateEntry(
                content_key=event.new_key, kind=target.kind, text=event.new_text
            )
        successor.status = "active"
        successor.superseded_by = ""
        if event.target_key not in successor.supersedes:
            successor.supersedes.append(event.target_key)
        if not successor.last_event_time or _parse_time(event.event_time) > _parse_time(successor.last_event_time):
            successor.last_event_time = event.event_time
        successor.events.append(event.event_id)
        if not successor.introduced_by:
            successor.introduced_by = event.event_id
    elif event.kind == "retract":
        target.status = "retracted"
    else:
        target.status = "tombstoned"
    return "approved"


def compute_atom_state(paths: HarnessPaths, *, as_of: str | None = None) -> AtomLifecycleState:
    return fold_lifecycle(load_revisable_atoms(paths), load_lifecycle_records(paths), as_of=as_of)


def inactive_atom_refs(paths: HarnessPaths, *, as_of: str | None = None) -> set[str]:
    """Refs hidden from default retrieval and promotion.

    ``claim:<atom_id>`` / ``decision:<atom_id>`` for extracted atoms and
    ``<kind>-revision:<event_id>`` for statements that exist only in the ledger. With
    ``as_of``, statements introduced by revisions approved after that time are hidden too.
    """

    if not lifecycle_ledger_path(paths).exists():
        return set()
    state = compute_atom_state(paths, as_of=as_of)
    refs = {
        node_id
        for entry in state.atoms.values()
        if entry.status in INACTIVE_ATOM_STATUSES
        for node_id in entry.ref_ids()
    }
    if as_of:
        # Statements introduced by revisions approved after the cutoff did not exist yet.
        existing = {node_id for entry in state.atoms.values() for node_id in entry.ref_ids()}
        current = compute_atom_state(paths)
        refs |= {
            node_id
            for entry in current.atoms.values()
            for node_id in entry.ref_ids()
            if node_id not in existing
        }
    return refs


def approved_event_ids(paths: HarnessPaths, *, as_of: str | None = None) -> set[str]:
    """Revision events approved (and applied) by ``as_of``."""

    if not lifecycle_ledger_path(paths).exists():
        return set()
    state = compute_atom_state(paths, as_of=as_of)
    return {event_id for event_id, status in state.event_status.items() if status == "approved"}


def materialize_atom_state(paths: HarnessPaths) -> tuple[Path, AtomLifecycleState]:
    state = compute_atom_state(paths)
    path = lifecycle_state_path(paths)
    _write_json_atomic(path, state.to_dict())
    return path, state


def propose_atom_revision(
    *,
    paths: HarnessPaths,
    kind: str,
    target: str,
    evidence_refs: list[str],
    event_time: str,
    reason: str,
    new_text: str | None = None,
    base_revision: int | None = None,
    now: datetime | None = None,
) -> tuple[AtomRevisionEvent, bool]:
    """Append a proposal. Returns (event, created); re-proposing the same event is a no-op."""

    if kind not in EVENT_KINDS:
        raise ValueError(f"kind must be one of {', '.join(EVENT_KINDS)}")
    refs = sorted({ref.strip() for ref in evidence_refs if ref and ref.strip()})
    if not refs:
        raise ValueError("a revision needs at least one evidence reference")
    event_time_utc = _normalize_time(event_time)
    if not reason.strip():
        raise ValueError("a revision needs a reason")
    with _locked(paths):
        state = compute_atom_state(paths)
        target_key = _resolve_target(state, target)
        target_entry = state.atoms[target_key]
        new_key = ""
        clean_text = ""
        if kind == "revise":
            clean_text = (new_text or "").strip()
            if not clean_text:
                raise ValueError("revise needs --new-text")
            new_key = atom_content_key(target_entry.kind, clean_text)
            if new_key == target_key:
                raise ValueError("new text normalizes to the same atom; nothing to revise")
        elif new_text:
            raise ValueError(f"{kind} does not take new text")
        effective_base = target_entry.revision if base_revision is None else int(base_revision)
        # The base revision is part of the identity: a retry against the same base is a
        # no-op, while re-proposing a conflicted correction against a newer base is new.
        event_id = "rev-" + hashlib.sha256(
            json.dumps(
                [kind, target_key, new_key, refs, event_time_utc, effective_base], ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()[:20]
        if event_id in state.events:
            return state.events[event_id], False
        event = AtomRevisionEvent(
            event_id=event_id,
            kind=kind,
            target_key=target_key,
            target_kind=target_entry.kind,
            base_revision=effective_base,
            evidence_refs=refs,
            source_kind=source_kind_for_refs(paths=paths, refs=refs),
            event_time=event_time_utc,
            ingested_at=_iso(now or datetime.now(timezone.utc)),
            reason=reason.strip(),
            new_key=new_key,
            new_text=clean_text,
            target_text=target_entry.text,
            target_atom_ids=list(target_entry.atom_ids),
        )
        _append_record(paths, event.to_record())
        return event, True


def review_atom_revision(
    *,
    paths: HarnessPaths,
    event_id: str,
    decision: str,
    note: str = "",
    allow_weak_evidence: bool = False,
    now: datetime | None = None,
) -> str:
    """Record an approval or rejection and return the event's resulting status."""

    if decision not in REVIEW_DECISIONS:
        raise ValueError(f"decision must be one of {', '.join(REVIEW_DECISIONS)}")
    with _locked(paths):
        state = compute_atom_state(paths)
        event = state.events.get(event_id)
        if event is None:
            raise KeyError(f"unknown revision event: {event_id}")
        if state.event_status[event_id] != "proposed":
            raise ValueError(f"{event_id} is already {state.event_status[event_id]}")
        weak = event.source_kind not in {SOURCE_KIND_USER, SOURCE_KIND_TOOL}
        if decision == "approved" and event.target_kind == "decision" and weak and not allow_weak_evidence:
            raise ValueError(
                f"{event_id} revises a decision on {event.source_kind} evidence only; "
                "cite user or tool messages, or pass --allow-weak-evidence after checking it"
            )
        _append_record(
            paths,
            {
                "record": "review",
                "event_id": event_id,
                "decision": decision,
                "note": note,
                "forced_weak_evidence": bool(decision == "approved" and event.target_kind == "decision" and weak),
                "reviewed_at": _iso(now or datetime.now(timezone.utc)),
            },
        )
        return compute_atom_state(paths).event_status[event_id]


def _resolve_target(state: AtomLifecycleState, target: str) -> str:
    value = target.strip()
    if value in state.atoms:
        return value
    matches = [key for key, entry in state.atoms.items() if value in entry.atom_ids]
    if len(matches) == 1:
        return matches[0]
    raise KeyError(f"no claim/decision atom in this project matches {target!r}")


def _locked(paths: HarnessPaths):
    return _LockContext(_lock(paths))


class _LockContext:
    def __init__(self, lock: InterProcessFileLock) -> None:
        self._lock = lock

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def _append_record(paths: HarnessPaths, record: dict[str, Any]) -> None:
    path = lifecycle_ledger_path(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn final line must not hide the rest of the ledger
        if isinstance(payload, dict):
            records.append(payload)
    return records


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _normalize_time(value: str) -> str:
    try:
        return _iso(_parse_time(value.strip()))
    except ValueError as exc:
        raise ValueError(f"event time must be ISO-8601, got {value!r}") from exc


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()
