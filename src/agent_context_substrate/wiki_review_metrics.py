"""Local review history, split by writing path; never infer human effort."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import subprocess

from .process_lock import InterProcessFileLock
from .token_budget import BudgetExceeded

REASONS = {"judge_failure", "insufficient_evidence", "unknown_location", "human_edit_conflict", "other"}
RETRY_OUTCOMES = {"not_attempted", "succeeded", "exhausted", "not_retryable"}


def is_transient_judge_error(error: Exception) -> bool:
    if isinstance(error, BudgetExceeded):
        return False
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired, ConnectionError)):
        return True
    status = getattr(error, "status_code", None)
    if status in {408, 429, 500, 502, 503, 504}:
        return True
    # CLI runtimes wrap transport failures in RuntimeError. Do not retry schema,
    # authentication, evidence, or policy failures based on generic 'failed' text.
    message = str(error).lower()
    return isinstance(error, RuntimeError) and any(
        token in message for token in ("timed out", "connection reset", "connection refused", "http 429", "http 503")
    )


def _time(now: datetime | None) -> datetime:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("review timestamps require a timezone")
    return value.astimezone(timezone.utc)


def record_review_event(
    project_root: Path | str,
    *,
    item_id: str,
    path_kind: str,
    reason: str,
    status: str = "waiting",
    human_edit_seconds: float = 0,
    retry_outcome: str = "not_attempted",
    retry_count: int = 0,
    evidence_refs: tuple[str, ...] | list[str] = (),
    now: datetime | None = None,
) -> dict:
    if path_kind not in {"patch", "compile"} or reason not in REASONS:
        raise ValueError("invalid review path or reason")
    if status not in {"waiting", "resolved"} or retry_outcome not in RETRY_OUTCOMES:
        raise ValueError("invalid review status or retry outcome")
    if not item_id.strip() or not math.isfinite(human_edit_seconds) or human_edit_seconds < 0:
        raise ValueError("item ID and nonnegative finite human edit time required")
    if type(retry_count) is not int or retry_count < 0:
        raise ValueError("retry_count must be a nonnegative integer")
    if any(not isinstance(ref, str) or not ref.strip() for ref in evidence_refs):
        raise ValueError("evidence refs must be nonempty strings")
    event = dict(
        item_id=item_id,
        path_kind=path_kind,
        reason=reason,
        status=status,
        human_edit_seconds=human_edit_seconds,
        retry_outcome=retry_outcome,
        retry_count=retry_count,
        evidence_refs=list(evidence_refs),
        timestamp=_time(now).isoformat(),
    )
    directory = Path(project_root) / "data/wiki_review"
    with InterProcessFileLock(directory / "events.lock"):
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event


def record_compile_review(project_root: Path | str, **kwargs) -> dict:
    return record_review_event(project_root, path_kind="compile", **kwargs)


def record_patch_judge_review(project_root: Path | str, *, packet_id: str, decision) -> None:
    """Best-effort diagnostics; exporting a verdict must not depend on metrics IO.

    A passing judge resolves only its own earlier review entry. This says nothing
    about whether the patch was subsequently published.
    """
    try:
        item_id = f"{packet_id}:judge"
        codes = " ".join(issue.code.lower() for issue in decision.issues)
        reason = (
            "human_edit_conflict"
            if any(t in codes for t in ("human_edit", "fingerprint", "manual_edit"))
            else "unknown_location"
            if any(t in codes for t in ("location", "target_missing", "ambiguous"))
            else "insufficient_evidence"
            if any(t in codes for t in ("evidence", "unsupported", "score"))
            else "judge_failure"
            if any(t in codes for t in ("judge_unavailable", "judge_disabled"))
            else "other"
        )
        if decision.decision != "review_required":
            path = Path(project_root) / "data/wiki_review/events.jsonl"
            history = (
                [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
                if path.is_file()
                else []
            )
            prior = next(
                (row for row in reversed(history) if row["item_id"] == item_id and row["path_kind"] == "patch"), None
            )
            if not prior or prior["status"] != "waiting":
                return
            reason = prior["reason"]
        record_review_event(
            project_root,
            item_id=item_id,
            path_kind="patch",
            reason=reason,
            status="waiting" if decision.decision == "review_required" else "resolved",
            retry_outcome=str(decision.metadata.get("retry_outcome", "not_attempted")),
            retry_count=int(decision.metadata.get("retry_count", 0)),
            evidence_refs=[ref for issue in decision.issues for ref in issue.evidence_refs],
        )
    except (OSError, ValueError, TypeError, KeyError):
        pass


def review_report(project_root: Path | str, *, now: datetime | None = None) -> dict:
    current = _time(now)
    path = Path(project_root) / "data/wiki_review/events.jsonl"
    events = (
        [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line] if path.exists() else []
    )
    result = {"schema_version": 1, "as_of": current.isoformat(), "paths": {}}
    for kind in ("patch", "compile"):
        rows = [event for event in events if event["path_kind"] == kind]
        histories = {}
        for event in rows:
            histories.setdefault(event["item_id"], []).append(event)
        waits = []
        for history in histories.values():
            # Each transition back into waiting starts a new review interval.
            opened = None
            seconds = 0.0
            for event in history:
                stamp = datetime.fromisoformat(event["timestamp"])
                if event["status"] == "waiting" and opened is None:
                    opened = stamp
                elif event["status"] == "resolved" and opened is not None:
                    seconds += max(0, (stamp - opened).total_seconds())
                    opened = None
            if opened is not None:
                seconds += max(0, (current - opened).total_seconds())
            waits.append(seconds / 86400)
        result["paths"][kind] = {
            "items": len(histories),
            "waiting": sum(h[-1]["status"] == "waiting" for h in histories.values()),
            "reasons": dict(Counter(row["reason"] for row in rows)),
            "waiting_days_total": sum(waits),
            "waiting_days_mean": sum(waits) / len(waits) if waits else None,
            "human_edit_seconds": sum(row["human_edit_seconds"] for row in rows),
            "retry_outcomes": dict(Counter(row["retry_outcome"] for row in rows)),
            "retry_count": sum(row["retry_count"] for row in rows),
        }
    return result
