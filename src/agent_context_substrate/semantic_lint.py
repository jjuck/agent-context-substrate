from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .atom_lifecycle import AtomLifecycleState
from .wiki_patches import WikiPatchProposal


@dataclass(frozen=True)
class SemanticLintIssue:
    code: str
    severity: str
    ref: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "ref": self.ref,
            "message": self.message,
        }


@dataclass(frozen=True)
class SemanticLintReport:
    issues: list[SemanticLintIssue]

    @property
    def ok(self) -> bool:
        return not self.issues

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "issues": [issue.to_dict() for issue in self.issues]}


def lint_promotion_substrate(
    *,
    promotions: list[dict[str, object]],
    patch_proposals: list[WikiPatchProposal],
    applied_patch_records: list[dict[str, object]],
    claim_atoms: list[dict[str, object]] | None = None,
    concept_atoms: list[dict[str, object]] | None = None,
    promotion_backlog_threshold: int | None = None,
    atom_lifecycle: AtomLifecycleState | None = None,
    revision_backlog_days: int = 14,
    now: datetime | None = None,
) -> SemanticLintReport:
    issues: list[SemanticLintIssue] = []
    promotion_candidate_ids = {str(candidate.get("candidate_id", "")) for candidate in promotions}
    applied_candidate_ids = {str(record.get("candidate_id", "")) for record in applied_patch_records}
    applied_patch_ids = {str(record.get("patch_id", "")) for record in applied_patch_records}

    for candidate in promotions:
        candidate_id = str(candidate.get("candidate_id", ""))
        ref = f"promotion:{candidate_id}"
        if not candidate.get("evidence"):
            issues.append(
                SemanticLintIssue(
                    code="promotion_missing_evidence",
                    severity="warning",
                    ref=ref,
                    message="Promotion candidate has no evidence refs.",
                )
            )
        if not str(candidate.get("target_page", "")).strip():
            issues.append(
                SemanticLintIssue(
                    code="promotion_missing_target_page",
                    severity="warning",
                    ref=ref,
                    message="Promotion candidate has no target_page and requires review.",
                )
            )
        if candidate.get("status") == "applied" and candidate_id not in applied_candidate_ids:
            issues.append(
                SemanticLintIssue(
                    code="applied_promotion_without_applied_patch",
                    severity="error",
                    ref=ref,
                    message="Promotion is marked applied but has no applied patch log record.",
                )
            )

    issues.extend(_lint_patch_proposals(
        patch_proposals,
        promotion_candidate_ids=promotion_candidate_ids,
        applied_patch_ids=applied_patch_ids,
    ))
    issues.extend(_lint_claim_atoms(claim_atoms or []))
    issues.extend(_lint_duplicate_concepts(concept_atoms or []))
    if promotion_backlog_threshold is not None:
        issues.extend(_lint_promotion_backlog(promotions, threshold=promotion_backlog_threshold))
    if atom_lifecycle is not None:
        issues.extend(
            _lint_atom_lifecycle(
                atom_lifecycle, backlog_days=revision_backlog_days, now=now or datetime.now(timezone.utc)
            )
        )

    return SemanticLintReport(issues=issues)


def _lint_patch_proposals(
    patch_proposals: list[WikiPatchProposal],
    *,
    promotion_candidate_ids: set[str],
    applied_patch_ids: set[str],
) -> list[SemanticLintIssue]:
    issues: list[SemanticLintIssue] = []
    for proposal in patch_proposals:
        for operation in proposal.operations:
            ref = f"wiki_patch:{operation.patch_id}"
            if operation.candidate_id not in promotion_candidate_ids:
                issues.append(
                    SemanticLintIssue(
                        code="patch_without_candidate",
                        severity="error",
                        ref=ref,
                        message=(
                            "Wiki patch operation references a missing promotion candidate: "
                            f"{operation.candidate_id}."
                        ),
                    )
                )
            if operation.status == "applied" and operation.patch_id not in applied_patch_ids:
                issues.append(
                    SemanticLintIssue(
                        code="applied_patch_missing_log",
                        severity="error",
                        ref=ref,
                        message="Wiki patch operation is marked applied but has no applied patch log record.",
                    )
                )
    return issues


def _lint_claim_atoms(claim_atoms: list[dict[str, object]]) -> list[SemanticLintIssue]:
    issues: list[SemanticLintIssue] = []
    duplicate_candidates: dict[str, list[str]] = defaultdict(list)
    stale_claims: list[tuple[str, str]] = []
    for claim in claim_atoms:
        atom_id = str(claim.get("atom_id", ""))
        if not claim.get("source_refs"):
            issues.append(
                SemanticLintIssue(
                    code="claim_without_source",
                    severity="error",
                    ref=f"claim:{atom_id}",
                    message="Claim atom has no source_refs.",
                )
            )
        status = str(claim.get("status", "active")).strip().lower()
        if status in {"stale", "deprecated"}:
            stale_claims.append((atom_id, status))
        if status == "active":
            normalized_text = _normalize_name(str(claim.get("text", "")))
            if normalized_text:
                duplicate_candidates[normalized_text].append(atom_id)

    for normalized_text, atom_ids in sorted(duplicate_candidates.items()):
        if len(atom_ids) <= 1:
            continue
        issues.append(
            SemanticLintIssue(
                code="duplicate_claim",
                severity="warning",
                ref=f"claim:{normalized_text}",
                message=f"Active claim atoms duplicate the same normalized text: {', '.join(atom_ids)}.",
            )
        )
    for atom_id, status in stale_claims:
        issues.append(
            SemanticLintIssue(
                code="stale_claim",
                severity="warning",
                ref=f"claim:{atom_id}",
                message=f"Claim atom is marked {status} and should be reviewed before promotion.",
            )
        )
    return issues


def _lint_duplicate_concepts(concept_atoms: list[dict[str, object]]) -> list[SemanticLintIssue]:
    by_name: dict[str, list[str]] = defaultdict(list)
    for concept in concept_atoms:
        if str(concept.get("status", "active")) != "active":
            continue
        normalized = _normalize_name(str(concept.get("name", "")))
        if not normalized:
            continue
        by_name[normalized].append(str(concept.get("atom_id", "")))

    issues: list[SemanticLintIssue] = []
    for normalized, atom_ids in sorted(by_name.items()):
        if len(atom_ids) <= 1:
            continue
        issues.append(
            SemanticLintIssue(
                code="duplicate_concept",
                severity="warning",
                ref=f"concept:{normalized}",
                message=f"Active concept atoms duplicate the same normalized name: {', '.join(atom_ids)}.",
            )
        )
    return issues


def _lint_promotion_backlog(promotions: list[dict[str, object]], *, threshold: int) -> list[SemanticLintIssue]:
    pending_count = sum(1 for item in promotions if item.get("status") == "pending")
    if pending_count < threshold:
        return []
    return [
        SemanticLintIssue(
            code="promotion_backlog",
            severity="warning",
            ref="promotions:pending",
            message=f"Pending promotion backlog is {pending_count}, meeting or exceeding threshold {threshold}.",
        )
    ]


def _lint_atom_lifecycle(
    state: AtomLifecycleState, *, backlog_days: int, now: datetime
) -> list[SemanticLintIssue]:
    issues: list[SemanticLintIssue] = []
    backlog_cutoff = now - timedelta(days=backlog_days)
    for event_id, event in state.events.items():
        status = state.event_status[event_id]
        ref = f"revision:{event_id}"
        if status in {"conflict", "stale"}:
            issues.append(
                SemanticLintIssue(
                    code=f"atom_revision_{status}",
                    severity="warning",
                    ref=ref,
                    message=(
                        f"Approved {event.kind} of {event.target_key} was not applied ({status}); "
                        "re-propose it against the current revision if the evidence still holds."
                    ),
                )
            )
        elif status == "proposed" and event.ingested_at:
            ingested = datetime.fromisoformat(event.ingested_at.replace("Z", "+00:00"))
            if ingested.tzinfo is None:
                ingested = ingested.replace(tzinfo=timezone.utc)
            if ingested < backlog_cutoff:
                issues.append(
                    SemanticLintIssue(
                        code="atom_revision_backlog",
                        severity="warning",
                        ref=ref,
                        message=f"Revision proposal has waited for review more than {backlog_days} days.",
                    )
                )
        if event_id in state.weak_approvals:
            issues.append(
                SemanticLintIssue(
                    code="atom_revision_weak_decision",
                    severity="warning",
                    ref=ref,
                    message=(
                        f"Decision {event.target_key} was revised on {event.source_kind} evidence only "
                        "(approved with --allow-weak-evidence)."
                    ),
                )
            )
    return issues


def _normalize_name(value: str) -> str:
    return " ".join(value.strip().casefold().split())


def render_semantic_lint_report(report: SemanticLintReport) -> str:
    lines = [f"semantic_lint ok={report.ok} issues={len(report.issues)}"]
    for issue in report.issues:
        lines.append(f"{issue.severity} {issue.code} {issue.ref} - {issue.message}")
    return "\n".join(lines)
