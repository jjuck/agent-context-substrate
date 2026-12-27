from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from pathlib import Path

from .artifact_pipeline import REVISION_PROMOTIONS_ID
from .atom_lifecycle import (
    compute_atom_state, inactive_atom_refs, INACTIVE_ATOM_STATUSES, lifecycle_ledger_path, revision_node_id,
)
from .atoms import atom_content_key
from .paths import HarnessPaths
from .promotions import read_evidence_atom_keys
from .retrieval_ids import encode_hit_id
from .retrieval_scoring import make_snippet, score_text
from .retrieval_sources import iter_jsonl_objects, json_search_text, load_json_list, load_json_object
from .retrieval_types import RetrievalHit
from .safe_paths import is_safe_project_artifact_path, safe_child_path


_PROMOTION_PREFIX = ("data", "promotions")
_WIKI_PATCH_PREFIX = ("data", "wiki_patches")
_APPLIED_PATCH_PREFIX = ("data", "wiki_patches")


RETIRED_PROMOTION_STATUSES = frozenset({"superseded"})
_PROPOSAL_REVIEW_FIELDS = {"status", "reviewed_at", "reviewer", "review_note", "created_at", "duplicate_of"}


def _string_list(value: object) -> list[str]:
    return [str(item) for item in value if item] if isinstance(value, list) else []


def _candidate_ids(record: dict) -> set[str]:
    ids = set(_string_list(record.get("candidate_ids")))
    if candidate_id := record.get("candidate_id"):
        ids.add(str(candidate_id))
    return ids


def proposal_digest(record: dict) -> str:
    content = {key: value for key, value in record.items() if key not in _PROPOSAL_REVIEW_FIELDS}
    return sha256(json_search_text(content).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _LifecycleEvidence:
    current_keys: dict[str, str]
    inactive_keys: set[str]
    inactive_refs: set[str]
    reused_refs: set[str]


class ProposalVisibility:
    """Resolve explicit proposal links against current evidence, once per packet per lookup."""

    def __init__(self, project_root: Path, *, as_of: str | None = None) -> None:
        self.project_root = project_root
        self.as_of = as_of
        self._promotions: dict[str, dict[str, dict]] = {}

    @cached_property
    def _lifecycle(self) -> _LifecycleEvidence:
        paths = HarnessPaths(project_root=self.project_root)
        if not lifecycle_ledger_path(paths).exists():
            return _LifecycleEvidence({}, set(), set(), set())
        state = compute_atom_state(paths, as_of=self.as_of)
        current = {ref: entry.content_key for entry in state.atoms.values() for ref in entry.ref_ids()}
        inactive = [entry for entry in state.atoms.values() if entry.status in INACTIVE_ATOM_STATUSES]
        inactive_refs = inactive_atom_refs(paths, as_of=self.as_of) if self.as_of else {
            ref for entry in inactive for ref in entry.ref_ids()
        }
        reused: set[str] = set()
        for event_id, event in state.events.items():
            if state.event_status.get(event_id) != "approved":
                continue
            for atom_id in event.target_atom_ids:
                ref = f"{event.target_kind}:{atom_id}"
                if ref in current and current[ref] != event.target_key:
                    reused.add(ref)
        return _LifecycleEvidence(current, {entry.content_key for entry in inactive}, inactive_refs, reused)

    def candidate_is_current(self, candidate: dict) -> bool:
        if str(candidate.get("status", "")) in RETIRED_PROMOTION_STATUSES:
            return False
        return not self._has_inactive_evidence(candidate, statement=str(candidate.get("proposed_change", "")))

    def patch_is_current(self, patch: dict, packet_id: str, *, applied: bool = False) -> bool:
        evidence = _string_list(patch.get("evidence"))
        candidate_ids = _candidate_ids(patch)
        if self._has_inactive_evidence(patch):
            return False
        if not packet_id or not candidate_ids:
            return True
        if packet_id not in self._promotions:
            self._promotions[packet_id] = self._load_promotions(packet_id)
        candidates = self._promotions[packet_id]
        snapshot = set(evidence) if applied else set()
        pinned = read_evidence_atom_keys(patch)
        for candidate_id in candidate_ids & candidates.keys():
            candidate = candidates[candidate_id]
            refs = _string_list(candidate.get("evidence"))
            if snapshot and not snapshot.issuperset(refs):
                continue  # The candidate slot now points at unrelated evidence.
            candidate_keys = read_evidence_atom_keys(candidate)
            if any(ref in pinned and not set(keys).issubset(pinned[ref]) for ref, keys in candidate_keys.items()):
                continue  # A newer candidate reuses the same ref but names a different statement.
            reused = self._lifecycle.reused_refs
            if any(ref in reused and not pinned.get(ref) for ref in refs) or not self.candidate_is_current(candidate):
                return False
        return True

    def legacy_replay_is_ambiguous(self, record: dict, packet_id: str) -> bool:
        reused = self._lifecycle.reused_refs
        if not reused:
            return False
        if reused.intersection(_string_list(record.get("evidence"))):
            return True
        if not packet_id:
            return False
        if packet_id not in self._promotions:
            self._promotions[packet_id] = self._load_promotions(packet_id)
        candidates = self._promotions[packet_id]
        return any(
            reused.intersection(_string_list(candidates[ref].get("evidence")))
            for ref in _candidate_ids(record) & candidates.keys()
        )

    def _has_inactive_evidence(self, record: dict, *, statement: str = "") -> bool:
        refs = _string_list(record.get("evidence"))
        if not refs:
            return False
        view = self._lifecycle
        if view.inactive_refs.intersection(refs):
            return True
        pinned = read_evidence_atom_keys(record)
        for ref in refs:
            if keys := pinned.get(ref):
                if view.inactive_keys.intersection(keys) or (ref in view.current_keys and view.current_keys[ref] not in keys):
                    return True
            elif ref in view.reused_refs:
                kind = ref.partition(":")[0]
                # Old candidate rows contain the original claim verbatim. Old patches do not.
                if not statement or atom_content_key(kind, statement) != view.current_keys[ref]:
                    return True
        # A generated correction cites the full revision chain. Its ID names the terminal event only.
        revision_ids = {candidate for candidate in _candidate_ids(record) if candidate.startswith(f"{REVISION_PROMOTIONS_ID}-")}
        if not revision_ids:
            return False
        for ref in refs:
            if ref.startswith("revision:"):
                event = ref.removeprefix("revision:")
                if revision_node_id("claim", event) in view.inactive_refs and any(
                    candidate.endswith(f"-{event}") for candidate in revision_ids
                ):
                    return True
        return False

    def _load_promotions(self, packet_id: str) -> dict[str, dict]:
        directory = self.project_root.joinpath(*_PROMOTION_PREFIX)
        try:
            path = safe_child_path(directory, packet_id, ".json", label="packet id")
        except ValueError:
            return {}
        if not is_safe_project_artifact_path(path, self.project_root, *_PROMOTION_PREFIX):
            return {}
        return {
            str(item["candidate_id"]): item
            for item in load_json_list(path) or []
            if isinstance(item, dict) and item.get("candidate_id") and str(item.get("packet_id") or packet_id) == packet_id
        }


def search_promotions(
    terms: list[str], project_root: Path, *, include_history: bool = False, as_of: str | None = None,
) -> list[RetrievalHit]:
    """Search promotion candidates; retired (superseded) ones only with ``include_history``."""
    promotions_dir = project_root / "data" / "promotions"
    if not promotions_dir.exists():
        return []
    hits: list[RetrievalHit] = []
    visibility = None if include_history else ProposalVisibility(project_root, as_of=as_of)
    for path in sorted(promotions_dir.glob("*.json")):
        if not is_safe_project_artifact_path(path, project_root, *_PROMOTION_PREFIX):
            continue
        payload = load_json_list(path)
        if payload is None:
            continue
        rel_path = path.relative_to(project_root).as_posix()
        for candidate in payload:
            if not isinstance(candidate, dict):
                continue
            content = json_search_text(candidate)
            score = score_text(content, terms)
            if score <= 0:
                continue
            if visibility is not None and not visibility.candidate_is_current(candidate):
                continue
            candidate_id = str(candidate.get("candidate_id", ""))
            packet_id = str(candidate.get("packet_id", ""))
            evidence = _string_list(candidate.get("evidence"))
            provenance = [f"promotion:{candidate_id}", *evidence] if candidate_id else evidence
            title = candidate_id or f"Promotion candidate in {path.name}"
            hit_payload = {
                "source_type": "promotion_candidate",
                "source_path": rel_path,
                "candidate_id": candidate_id,
                "packet_id": packet_id,
                "proposal_digest": proposal_digest(candidate),
                "title": title,
                "provenance": provenance,
            }
            hits.append(
                RetrievalHit(
                    hit_id=encode_hit_id(hit_payload),
                    source_type="promotion_candidate",
                    source_path=rel_path,
                    title=title,
                    snippet=make_snippet(content, terms),
                    score=score,
                    provenance=provenance,
                )
            )
    return hits


def search_wiki_patches(
    terms: list[str], project_root: Path, *, include_history: bool = False, as_of: str | None = None,
) -> list[RetrievalHit]:
    wiki_patches_dir = project_root / "data" / "wiki_patches"
    if not wiki_patches_dir.exists():
        return []
    hits: list[RetrievalHit] = []
    visibility = None if include_history else ProposalVisibility(project_root, as_of=as_of)
    for path in sorted(wiki_patches_dir.glob("*.json")):
        if not is_safe_project_artifact_path(path, project_root, *_WIKI_PATCH_PREFIX):
            continue
        proposal = load_json_object(path)
        if proposal is None:
            continue
        rel_path = path.relative_to(project_root).as_posix()
        packet_id = str(proposal.get("packet_id", ""))
        for operation in proposal.get("operations", []):
            if not isinstance(operation, dict):
                continue
            content = json_search_text(operation)
            score = score_text(content, terms)
            if score <= 0:
                continue
            if visibility is not None and not visibility.patch_is_current(operation, packet_id):
                continue
            patch_id = str(operation.get("patch_id", ""))
            candidate_id = str(operation.get("candidate_id", ""))
            evidence = _string_list(operation.get("evidence"))
            provenance = [f"wiki-patch:{patch_id}", *evidence] if patch_id else evidence
            title = patch_id or f"Wiki patch in {path.name}"
            hit_payload = {
                "source_type": "wiki_patch",
                "source_path": rel_path,
                "patch_id": patch_id,
                "candidate_id": candidate_id,
                "packet_id": packet_id,
                "proposal_digest": proposal_digest(operation),
                "title": title,
                "provenance": provenance,
            }
            hits.append(
                RetrievalHit(
                    hit_id=encode_hit_id(hit_payload),
                    source_type="wiki_patch",
                    source_path=rel_path,
                    title=title,
                    snippet=make_snippet(content, terms),
                    score=score,
                    provenance=provenance,
                )
            )
    applied_log = wiki_patches_dir / "applied.jsonl"
    if applied_log.exists() and is_safe_project_artifact_path(applied_log, project_root, *_APPLIED_PATCH_PREFIX):
        hits.extend(_search_applied_patch_log(terms, project_root, applied_log, visibility))
    return hits


def search_applied_patch_log(
    terms: list[str], project_root: Path, path: Path, *, include_history: bool = False, as_of: str | None = None,
) -> list[RetrievalHit]:
    visibility = None if include_history else ProposalVisibility(project_root, as_of=as_of)
    return _search_applied_patch_log(terms, project_root, path, visibility)


def _search_applied_patch_log(
    terms: list[str], project_root: Path, path: Path, visibility: ProposalVisibility | None,
) -> list[RetrievalHit]:
    hits: list[RetrievalHit] = []
    rel_path = path.relative_to(project_root).as_posix()
    for line_index, record in iter_jsonl_objects(path):
        content = json_search_text(record)
        score = score_text(content, terms)
        if score <= 0:
            continue
        patch_id = str(record.get("patch_id", ""))
        candidate_id = str(record.get("candidate_id", ""))
        packet_id = str(record.get("packet_id", ""))
        if visibility is not None and not visibility.patch_is_current(record, packet_id, applied=True):
            continue
        provenance = [f"applied-patch:{patch_id}"] if patch_id else [f"applied-patch-line:{line_index}"]
        title = patch_id or f"Applied patch line {line_index}"
        payload = {
            "source_type": "applied_patch",
            "source_path": rel_path,
            "line_index": line_index,
            "record_digest": sha256(content.encode("utf-8")).hexdigest(),
            "patch_id": patch_id,
            "candidate_id": candidate_id,
            "packet_id": packet_id,
            "title": title,
            "provenance": provenance,
        }
        hits.append(
            RetrievalHit(
                hit_id=encode_hit_id(payload),
                source_type="applied_patch",
                source_path=rel_path,
                title=title,
                snippet=make_snippet(content, terms),
                score=score,
                provenance=provenance,
            )
        )
    return hits


def find_applied_patch_record(path: Path, payload: dict) -> tuple[int, dict]:
    """Reopen the same applied record after the journal moves or is rewritten."""
    digest = payload.get("record_digest")
    keys = ("patch_id", "candidate_id", "packet_id")
    matches = (
        (line_index, record) for line_index, record in iter_jsonl_objects(path)
        if all(str(record.get(key, "")) == str(payload.get(key, "")) for key in keys)
    )
    if digest is not None:
        for line_index, record in matches:
            if sha256(json_search_text(record).encode("utf-8")).hexdigest() == digest:
                return line_index, record
    elif payload.get("patch_id"):
        # Earlier hits stored only these identifiers. Reject an ambiguous apply attempt.
        match = next(matches, None)
        if match is not None and next(matches, None) is None:
            return match
    raise ValueError("Applied patch hit no longer matches the journal. Search again for the patch.")
