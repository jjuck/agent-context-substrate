from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_context_substrate.semantic_lint import (  # noqa: E402
    SemanticLintIssue,
    SemanticLintReport,
    lint_promotion_substrate,
    render_semantic_lint_report,
)
from agent_context_substrate.wiki_patches import WikiPatchOperation, WikiPatchProposal  # noqa: E402


def test_lint_promotion_substrate_reports_missing_evidence_and_target() -> None:
    report = lint_promotion_substrate(
        promotions=[
            {
                "candidate_id": "packet-1-candidate-1",
                "packet_id": "packet-1",
                "status": "pending",
                "target_page": "",
                "evidence": [],
            }
        ],
        patch_proposals=[],
        applied_patch_records=[],
    )

    assert report == SemanticLintReport(
        issues=[
            SemanticLintIssue(
                code="promotion_missing_evidence",
                severity="warning",
                ref="promotion:packet-1-candidate-1",
                message="Promotion candidate has no evidence refs.",
            ),
            SemanticLintIssue(
                code="promotion_missing_target_page",
                severity="warning",
                ref="promotion:packet-1-candidate-1",
                message="Promotion candidate has no target_page and requires review.",
            ),
        ]
    )
    assert not report.ok


def test_lint_promotion_substrate_reports_applied_promotion_without_applied_patch_log() -> None:
    report = lint_promotion_substrate(
        promotions=[
            {
                "candidate_id": "packet-1-candidate-1",
                "packet_id": "packet-1",
                "status": "applied",
                "target_page": "summarization",
                "evidence": ["claim:packet-1-claim-1"],
            }
        ],
        patch_proposals=[
            WikiPatchProposal(
                proposal_id="packet-1-wiki-patch-proposal",
                packet_id="packet-1",
                status="proposed",
                operations=[
                    WikiPatchOperation(
                        patch_id="packet-1-patch-1",
                        candidate_id="packet-1-candidate-1",
                        target="concepts/summarization.md",
                        operation="insert_claim_block",
                        rationale="Apply candidate.",
                        evidence=["claim:packet-1-claim-1"],
                        risk="low",
                        diff={"before": "", "after": "managed block"},
                        status="proposed",
                    )
                ],
            )
        ],
        applied_patch_records=[],
    )

    assert report.issues == [
        SemanticLintIssue(
            code="applied_promotion_without_applied_patch",
            severity="error",
            ref="promotion:packet-1-candidate-1",
            message="Promotion is marked applied but has no applied patch log record.",
        )
    ]
    assert not report.ok


def test_lint_promotion_substrate_accepts_applied_promotion_with_log() -> None:
    report = lint_promotion_substrate(
        promotions=[
            {
                "candidate_id": "packet-1-candidate-1",
                "packet_id": "packet-1",
                "status": "applied",
                "target_page": "summarization",
                "evidence": ["claim:packet-1-claim-1"],
            }
        ],
        patch_proposals=[],
        applied_patch_records=[{"candidate_id": "packet-1-candidate-1", "patch_id": "packet-1-patch-1"}],
    )

    assert report.ok
    assert report.issues == []


def test_lint_promotion_substrate_reports_patch_candidate_and_log_integrity() -> None:
    report = lint_promotion_substrate(
        promotions=[
            {
                "candidate_id": "packet-1-candidate-1",
                "packet_id": "packet-1",
                "status": "pending",
                "target_page": "summarization",
                "evidence": ["claim:packet-1-claim-1"],
            }
        ],
        patch_proposals=[
            WikiPatchProposal(
                proposal_id="packet-1-wiki-patch-proposal",
                packet_id="packet-1",
                status="proposed",
                operations=[
                    WikiPatchOperation(
                        patch_id="packet-1-patch-missing-candidate",
                        candidate_id="packet-1-candidate-missing",
                        target="concepts/summarization.md",
                        operation="insert_claim_block",
                        rationale="Candidate id should exist.",
                        evidence=["claim:packet-1-claim-1"],
                        risk="low",
                        diff={"before": "", "after": "managed block"},
                        status="proposed",
                    ),
                    WikiPatchOperation(
                        patch_id="packet-1-patch-applied-without-log",
                        candidate_id="packet-1-candidate-1",
                        target="concepts/summarization.md",
                        operation="insert_claim_block",
                        rationale="Applied patches need an applied log record.",
                        evidence=["claim:packet-1-claim-1"],
                        risk="low",
                        diff={"before": "", "after": "managed block"},
                        status="applied",
                    ),
                ],
            )
        ],
        applied_patch_records=[],
    )

    assert report.issues == [
        SemanticLintIssue(
            code="patch_without_candidate",
            severity="error",
            ref="wiki_patch:packet-1-patch-missing-candidate",
            message="Wiki patch operation references a missing promotion candidate: packet-1-candidate-missing.",
        ),
        SemanticLintIssue(
            code="applied_patch_missing_log",
            severity="error",
            ref="wiki_patch:packet-1-patch-applied-without-log",
            message="Wiki patch operation is marked applied but has no applied patch log record.",
        ),
    ]
    assert not report.ok


def test_lint_promotion_substrate_reports_claims_without_source_and_duplicate_concepts() -> None:
    report = lint_promotion_substrate(
        promotions=[],
        patch_proposals=[],
        applied_patch_records=[],
        claim_atoms=[{"atom_id": "claim-1", "text": "Unsupported claim", "source_refs": []}],
        concept_atoms=[
            {"atom_id": "concept-1", "name": "Packet Only", "status": "active"},
            {"atom_id": "concept-2", "name": "packet  only", "status": "active"},
            {"atom_id": "concept-3", "name": "packet only", "status": "deprecated"},
        ],
    )

    assert report.issues == [
        SemanticLintIssue(
            code="claim_without_source",
            severity="error",
            ref="claim:claim-1",
            message="Claim atom has no source_refs.",
        ),
        SemanticLintIssue(
            code="duplicate_concept",
            severity="warning",
            ref="concept:packet only",
            message="Active concept atoms duplicate the same normalized name: concept-1, concept-2.",
        ),
    ]


def test_lint_promotion_substrate_reports_duplicate_and_stale_claim_atoms() -> None:
    report = lint_promotion_substrate(
        promotions=[],
        patch_proposals=[],
        applied_patch_records=[],
        claim_atoms=[
            {
                "atom_id": "claim-1",
                "text": "Recovery mode is exposed to agents.",
                "source_refs": ["summary:1"],
                "status": "active",
            },
            {
                "atom_id": "claim-2",
                "text": " recovery   mode is exposed to agents. ",
                "source_refs": ["summary:2"],
                "status": "active",
            },
            {
                "atom_id": "claim-3",
                "text": "Legacy session resume path remains primary.",
                "source_refs": ["summary:3"],
                "status": "stale",
            },
        ],
    )

    assert report.issues == [
        SemanticLintIssue(
            code="duplicate_claim",
            severity="warning",
            ref="claim:recovery mode is exposed to agents.",
            message="Active claim atoms duplicate the same normalized text: claim-1, claim-2.",
        ),
        SemanticLintIssue(
            code="stale_claim",
            severity="warning",
            ref="claim:claim-3",
            message="Claim atom is marked stale and should be reviewed before promotion.",
        ),
    ]


def test_lint_promotion_substrate_reports_promotion_backlog() -> None:
    report = lint_promotion_substrate(
        promotions=[
            {"candidate_id": "cand-1", "status": "pending", "target_page": "Concept.md", "evidence": ["claim:1"]},
            {"candidate_id": "cand-2", "status": "pending", "target_page": "Concept.md", "evidence": ["claim:2"]},
            {"candidate_id": "cand-3", "status": "applied", "target_page": "Concept.md", "evidence": ["claim:3"]},
        ],
        patch_proposals=[],
        applied_patch_records=[{"candidate_id": "cand-3", "patch_id": "patch-3"}],
        promotion_backlog_threshold=2,
    )

    assert report.issues == [
        SemanticLintIssue(
            code="promotion_backlog",
            severity="warning",
            ref="promotions:pending",
            message="Pending promotion backlog is 2, meeting or exceeding threshold 2.",
        )
    ]


def test_render_semantic_lint_report() -> None:
    report = SemanticLintReport(
        issues=[
            SemanticLintIssue(
                code="promotion_missing_evidence",
                severity="warning",
                ref="promotion:packet-1-candidate-1",
                message="Promotion candidate has no evidence refs.",
            )
        ]
    )

    text = render_semantic_lint_report(report)

    assert "semantic_lint ok=False issues=1" in text
    assert "warning promotion_missing_evidence promotion:packet-1-candidate-1" in text


def _claim(session: str, number: int, text: str, **extra: object) -> dict[str, object]:
    return {
        "atom_id": f"{session}-claim-{number}",
        "session_id": session,
        "text": text,
        "source_refs": ["packet:x"],
        "status": "active",
        **extra,
    }


def _codes(**kwargs: object) -> list[str]:
    inputs: dict[str, object] = {"promotions": [], "patch_proposals": [], "applied_patch_records": [], **kwargs}
    return [issue.code for issue in lint_promotion_substrate(**inputs).issues]  # type: ignore[arg-type]


def test_candidates_applied_by_one_patch_are_all_logged() -> None:
    promotions = [
        {"candidate_id": f"c-{index}", "status": "applied", "target_page": "p", "evidence": ["e"]} for index in (1, 2, 3)
    ]
    log = [{"patch_id": "patch-1", "candidate_id": "c-1", "candidate_ids": ["c-1", "c-2"]}]

    report = lint_promotion_substrate(promotions=promotions, patch_proposals=[], applied_patch_records=log)

    assert [(issue.code, issue.ref) for issue in report.issues] == [
        ("applied_promotion_without_applied_patch", "promotion:c-3")
    ]


def test_closed_candidates_are_not_reported_as_needing_review() -> None:
    closed = [{"candidate_id": s, "status": s} for s in ("rejected", "expired", "duplicate", "superseded")]

    assert _codes(promotions=closed) == []
    assert _codes(promotions=[{"candidate_id": "c", "status": "accepted"}]) == [
        "promotion_missing_evidence",
        "promotion_missing_target_page",
    ]


def test_claims_with_other_numbers_conflict_only_across_sessions() -> None:
    first = _claim("s1", 1, "The finalize lock timeout is 30 seconds")
    second = _claim("s2", 1, "The finalize lock timeout is 45 seconds")

    assert _codes(claim_atoms=[first, second]) == ["claim_value_conflict"]
    assert _codes(claim_atoms=[first, {**second, "session_id": "s1"}]) == []
    assert _codes(claim_atoms=[first, {**second, "status": "superseded"}]) == []
    # Almost only numbers: nothing says the two describe the same thing.
    assert _codes(claim_atoms=[_claim("s1", 1, "2026-11-03 20:21, ok"), _claim("s2", 1, "2026-11-04 08:10, ok")]) == []


def test_near_duplicate_and_fragment_claims() -> None:
    near = [
        _claim("s1", 1, "Use it selectively for high-output commands when token savings outweigh fidelity risk."),
        _claim("s2", 1, "Use RTK selectively for high-output commands when token savings outweigh fidelity risk."),
        _claim("s3", 1, "A short unrelated statement about wiki pages."),
    ]
    assert _codes(claim_atoms=near) == ["near_duplicate_claim"]
    assert _codes(claim_atoms=[_claim("s1", 1, "00_관리"), _claim("s1", 2, "주요 코드 변경 사항 목록:")]) == [
        "low_signal_claim",
        "low_signal_claim",
    ]


def test_open_questions_go_stale() -> None:
    from datetime import datetime, timezone

    questions = [
        {"atom_id": "q1", "text": "Old?", "status": "open", "first_seen": "2026-08-11T00:00:00+09:00"},
        {"atom_id": "q2", "text": "Seen again?", "status": "open", "first_seen": "2026-08-11", "last_seen": "2026-12-17"},
        {"atom_id": "q3", "text": "Answered?", "status": "answered", "first_seen": "2026-08-11"},
        {"atom_id": "q4", "text": "Undated?", "status": "open", "first_seen": ""},
    ]
    report = lint_promotion_substrate(
        promotions=[],
        patch_proposals=[],
        applied_patch_records=[],
        question_atoms=questions,
        now=datetime(2026, 12, 18, tzinfo=timezone.utc),
    )

    assert [(issue.code, issue.ref) for issue in report.issues] == [("stale_open_question", "question:q1")]
