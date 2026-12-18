"""Promotion review queue: overview, batch review, expiry and duplicate handling.

Promotion candidates live in ``data/promotions/<packet_id>.json`` (one list per
packet). Finalizing a session rewrites its packet file every turn, so this module
also carries review decisions across those rewrites and marks candidates that
repeat a claim already queued or applied elsewhere.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
import json
import re

from .paths import HarnessPaths
from .process_lock import InterProcessFileLock
from .promotions import PromotionCandidate, render_promotion_candidates_markdown


ACTIVE_STATUSES = frozenset({"pending"})
# Statuses that hold a claim's place: a new candidate repeating one of these is a duplicate.
CLAIM_HOLDING_STATUSES = frozenset({"pending", "accepted", "applied"})
REVIEW_FIELDS = ("reviewed_at", "reviewer", "review_note", "duplicate_of")
_TRAILING_PUNCTUATION = re.compile(r"[\s.。!?！？,;:]+$")


@dataclass(frozen=True)
class QueueItem:
    candidate_id: str
    packet_id: str
    status: str
    target_page: str
    kind: str
    confidence: float
    proposed_change: str
    queued_at: datetime
    path: Path

    @property
    def claim_key(self) -> tuple[str, str]:
        return claim_key(self.target_page, self.proposed_change)


@dataclass
class ReviewPlan:
    """Status changes to write: candidate_id -> (new status, extra fields)."""

    changes: dict[str, tuple[str, dict[str, str]]] = field(default_factory=dict)

    def add(self, item: QueueItem, status: str, **extra: str) -> None:
        self.changes[item.candidate_id] = (status, {key: value for key, value in extra.items() if value})


def promotions_lock(paths: HarnessPaths) -> InterProcessFileLock:
    return InterProcessFileLock(paths.index_dir / "promotions.lock", timeout_seconds=30.0)


def normalize_claim_text(text: str) -> str:
    collapsed = " ".join(str(text).split()).casefold()
    return _TRAILING_PUNCTUATION.sub("", collapsed)


def claim_key(target_page: object, proposed_change: object) -> tuple[str, str]:
    return (" ".join(str(target_page or "").split()).casefold(), normalize_claim_text(str(proposed_change or "")))


def load_queue(paths: HarnessPaths) -> list[QueueItem]:
    """All candidates. Age comes from ``created_at``, else the packet's ledger time, else the file time."""

    items: list[QueueItem] = []
    promotions_dir = paths.project_root / "data" / "promotions"
    if not promotions_dir.exists():
        return items
    ledger_times = _ledger_finalize_times(paths)
    for path in sorted(promotions_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            file_time = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except (OSError, ValueError):
            continue
        if not isinstance(payload, list):
            continue
        for raw in payload:
            if not isinstance(raw, dict) or not raw.get("candidate_id"):
                continue
            try:
                confidence = float(raw.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            packet_id = str(raw.get("packet_id") or path.stem)
            queued_at = _parse_time(raw.get("created_at")) or ledger_times.get(packet_id) or file_time
            items.append(
                QueueItem(
                    candidate_id=str(raw["candidate_id"]),
                    packet_id=packet_id,
                    status=str(raw.get("status") or "unknown"),
                    target_page=str(raw.get("target_page") or ""),
                    kind=str(raw.get("kind") or ""),
                    confidence=confidence,
                    proposed_change=str(raw.get("proposed_change") or ""),
                    queued_at=queued_at,
                    path=path,
                )
            )
    return items


def select_items(
    items: Iterable[QueueItem],
    *,
    statuses: Iterable[str] = ACTIVE_STATUSES,
    candidate_ids: Iterable[str] = (),
    target_pages: Iterable[str] = (),
    packet_ids: Iterable[str] = (),
    kinds: Iterable[str] = (),
    older_than_days: float | None = None,
    max_confidence: float | None = None,
    now: datetime | None = None,
) -> list[QueueItem]:
    wanted_statuses = {status.lower() for status in statuses}
    wanted_ids = set(candidate_ids)
    wanted_targets = {" ".join(target.split()).casefold() for target in target_pages}
    wanted_packets = set(packet_ids)
    wanted_kinds = set(kinds)
    cutoff = None
    if older_than_days is not None:
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=older_than_days)
    selected: list[QueueItem] = []
    for item in items:
        if wanted_statuses and item.status not in wanted_statuses:
            continue
        if wanted_ids and item.candidate_id not in wanted_ids:
            continue
        if wanted_targets and item.claim_key[0] not in wanted_targets:
            continue
        if wanted_packets and item.packet_id not in wanted_packets:
            continue
        if wanted_kinds and item.kind not in wanted_kinds:
            continue
        if cutoff is not None and item.queued_at > cutoff:
            continue
        if max_confidence is not None and item.confidence > max_confidence:
            continue
        selected.append(item)
    return selected


def plan_duplicates(items: Iterable[QueueItem]) -> ReviewPlan:
    """Mark pending candidates that repeat a claim for the same page.

    In each group the claim stays with an accepted/applied candidate if there is one,
    otherwise with the oldest pending candidate.
    """

    groups: dict[tuple[str, str], list[QueueItem]] = defaultdict(list)
    for item in items:
        if item.status in CLAIM_HOLDING_STATUSES and item.claim_key[1]:
            groups[item.claim_key].append(item)
    plan = ReviewPlan()
    for group in groups.values():
        if len(group) < 2:
            continue
        holders = [item for item in group if item.status != "pending"]
        ordered = sorted(group, key=lambda item: (item.queued_at, item.candidate_id))
        keeper = holders[0] if holders else ordered[0]
        for item in ordered:
            if item.status == "pending" and item.candidate_id != keeper.candidate_id:
                plan.add(item, "duplicate", duplicate_of=keeper.candidate_id)
    return plan


def summarize_queue(
    items: list[QueueItem],
    *,
    group_by: str = "target_page",
    now: datetime | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    current = now or datetime.now(timezone.utc)
    statuses = Counter(item.status for item in items)
    pending = [item for item in items if item.status in ACTIVE_STATUSES]
    duplicates = plan_duplicates(items).changes
    groups: dict[str, list[QueueItem]] = defaultdict(list)
    for item in pending:
        groups[_group_key(item, group_by)].append(item)
    rows = []
    for key, members in groups.items():
        oldest = min(member.queued_at for member in members)
        rows.append(
            {
                "group": key,
                "pending": len(members),
                "duplicates": sum(1 for member in members if member.candidate_id in duplicates),
                "oldest_age_days": round((current - oldest).total_seconds() / 86400, 1),
                "mean_confidence": round(sum(member.confidence for member in members) / len(members), 3),
                "sample": _clip(members[0].proposed_change),
            }
        )
    rows.sort(key=lambda row: (-row["pending"], row["group"]))
    ages = sorted((current - item.queued_at).total_seconds() / 86400 for item in pending)
    return {
        "total": len(items),
        "statuses": dict(statuses.most_common()),
        "pending": len(pending),
        "pending_duplicates": len(duplicates),
        "pending_age_days": {
            "median": round(ages[len(ages) // 2], 1) if ages else None,
            "over_14": sum(1 for age in ages if age > 14),
            "over_30": sum(1 for age in ages if age > 30),
        },
        "group_by": group_by,
        "group_count": len(rows),
        "groups": rows[:limit],
    }


def apply_review_plan(
    paths: HarnessPaths,
    plan: ReviewPlan,
    *,
    reviewer: str | None = None,
    note: str | None = None,
) -> dict[str, int]:
    """Write the planned statuses, only over candidates that are still pending."""

    if not plan.changes:
        return {}
    reviewed_at = datetime.now(timezone.utc).isoformat()
    # Rewriting a file changes its time, so first record the age of candidates that lack created_at.
    queued_at = {item.candidate_id: item.queued_at.isoformat() for item in load_queue(paths)}
    written: Counter[str] = Counter()
    promotions_dir = paths.project_root / "data" / "promotions"
    with promotions_lock(paths):
        for path in sorted(promotions_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, list):
                continue
            changed = False
            for raw in payload:
                if not isinstance(raw, dict):
                    continue
                if not raw.get("created_at") and str(raw.get("candidate_id") or "") in queued_at:
                    raw["created_at"] = queued_at[str(raw["candidate_id"])]
                change = plan.changes.get(str(raw.get("candidate_id") or ""))
                if change is None or raw.get("status") not in ACTIVE_STATUSES:
                    continue
                status, extra = change
                raw["status"] = status
                raw["reviewed_at"] = reviewed_at
                if reviewer and reviewer.strip():
                    raw["reviewer"] = reviewer.strip()
                if note and note.strip():
                    raw["review_note"] = note.strip()
                raw.update(extra)
                written[status] += 1
                changed = True
            if changed:
                write_promotion_file(path, payload)
    return dict(written)


def write_promotion_file(path: Path, payload: list[dict[str, Any]]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    candidates = []
    for raw in payload:
        try:
            candidates.append(PromotionCandidate.from_dict(raw))
        except (KeyError, TypeError, ValueError):
            continue
    path.with_suffix(".md").write_text(
        render_promotion_candidates_markdown(packet_id=path.stem, candidates=candidates),
        encoding="utf-8",
    )


def reconcile_new_candidates(
    *,
    paths: HarnessPaths,
    packet_id: str,
    candidates: list[PromotionCandidate],
    previous: list[Mapping[str, Any]] | None,
    now: datetime | None = None,
    previous_queued_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Serialize a packet's fresh candidates, keeping earlier reviews and marking duplicates.

    A re-finalized session regenerates its candidates as pending; a candidate whose
    claim was already reviewed in this packet keeps that review. A new pending
    candidate whose claim is pending, accepted or applied in another packet becomes
    ``duplicate`` of it.
    """

    reviewed: dict[tuple[str, str], Mapping[str, Any]] = {}
    first_seen: dict[tuple[str, str], str] = {}
    for raw in previous or []:
        if not isinstance(raw, Mapping):
            continue
        key = claim_key(raw.get("target_page"), raw.get("proposed_change"))
        if raw.get("created_at"):
            first_seen.setdefault(key, str(raw["created_at"]))
        elif previous_queued_at is not None:
            first_seen.setdefault(key, previous_queued_at.isoformat())
        if raw.get("status") not in ACTIVE_STATUSES:
            reviewed.setdefault(key, raw)
    created_at = (now or datetime.now(timezone.utc)).isoformat()
    elsewhere: dict[tuple[str, str], str] = {}
    for item in load_queue(paths):
        if item.packet_id != packet_id and item.status in CLAIM_HOLDING_STATUSES and item.claim_key[1]:
            current = elsewhere.get(item.claim_key)
            if current is None or item.status != "pending":
                elsewhere[item.claim_key] = item.candidate_id
    serialized: list[dict[str, Any]] = []
    for candidate in candidates:
        payload = candidate.to_dict()
        key = claim_key(candidate.target_page, candidate.proposed_change)
        # Keep the first time a claim was queued, so its age survives re-finalization.
        payload["created_at"] = first_seen.get(key, created_at)
        earlier = reviewed.get(key)
        if earlier is not None:
            payload["status"] = str(earlier.get("status"))
            for name in REVIEW_FIELDS:
                if earlier.get(name):
                    payload[name] = earlier[name]
        elif payload["status"] == "pending" and key[1] and key in elsewhere:
            payload["status"] = "duplicate"
            payload["duplicate_of"] = elsewhere[key]
        serialized.append(payload)
    return serialized


def render_queue_markdown(summary: Mapping[str, Any]) -> str:
    ages = summary["pending_age_days"]
    lines = [
        "# Promotion review queue",
        "",
        f"- candidates: {summary['total']} ({', '.join(f'{k} {v}' for k, v in summary['statuses'].items()) or 'none'})",
        f"- pending: {summary['pending']}, of which duplicates: {summary['pending_duplicates']}",
        f"- pending age (days): median {ages['median']}, over 14: {ages['over_14']}, over 30: {ages['over_30']}",
        "",
        f"## Pending by {summary['group_by']} ({summary['group_count']} groups)",
        "",
        "| pending | dupes | oldest (days) | confidence | group | sample |",
        "| ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for row in summary["groups"]:
        group = str(row["group"]).replace("|", "\\|") or "(none)"
        sample = str(row["sample"]).replace("|", "\\|")
        lines.append(
            f"| {row['pending']} | {row['duplicates']} | {row['oldest_age_days']} | "
            f"{row['mean_confidence']} | {group} | {sample} |"
        )
    return "\n".join(lines)


def _ledger_finalize_times(paths: HarnessPaths) -> dict[str, datetime]:
    """Packet id -> when its session was last finalized (session id doubles as packet id)."""

    try:
        payload = json.loads((paths.index_dir / "session_ledger.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    records = payload.get("session_finalize") if isinstance(payload, dict) else None
    times: dict[str, datetime] = {}
    if isinstance(records, dict):
        for session_id, record in records.items():
            if isinstance(record, dict):
                parsed = _parse_time(record.get("updated_at"))
                if parsed is not None:
                    times[str(session_id)] = parsed
    return times


def _group_key(item: QueueItem, group_by: str) -> str:
    if group_by == "packet":
        return item.packet_id
    if group_by == "kind":
        return item.kind
    return item.target_page or "(no target)"


def _parse_time(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _clip(text: str, limit: int = 80) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"
