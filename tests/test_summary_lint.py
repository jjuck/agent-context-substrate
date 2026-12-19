from dataclasses import replace
from pathlib import Path

import pytest
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_context_substrate.models import EvidenceBackedText, UnitSummaryV2  # noqa: E402
from agent_context_substrate.summarizer import build_micro_summary_v2, build_unit_summary_v2  # noqa: E402
from agent_context_substrate.summary_lint import lint_micro_summary_v2, lint_unit_summary_v2  # noqa: E402


def _raw_bundle() -> dict:
    return {
        "session": {"id": "session-lint", "source": "telegram", "title": "Summary lint"},
        "messages": [
            {"id": 1, "role": "user", "content": "Update README.md"},
            {"id": 2, "role": "assistant", "content": "Done.\n- Updated README.md"},
        ],
    }


def test_lint_micro_summary_v2_accepts_grounded_heuristic_summary() -> None:
    summary = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-lint")

    report = lint_micro_summary_v2(summary, raw_bundle=_raw_bundle())

    assert report.ok is True
    assert report.issue_count == 0
    assert report.issues == []


def test_lint_micro_summary_v2_reports_missing_and_invalid_evidence() -> None:
    summary = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-lint")
    bad_summary = replace(
        summary,
        decisions=[
            EvidenceBackedText(
                text="Decision without evidence",
                evidence_message_ids=[],
                confidence=0.5,
            ),
            EvidenceBackedText(
                text="Decision with invented message id",
                evidence_message_ids=[999],
                confidence=0.5,
            ),
        ],
    )

    report = lint_micro_summary_v2(bad_summary, raw_bundle=_raw_bundle())

    assert report.ok is False
    assert [issue.code for issue in report.issues] == ["evidence_required", "evidence_exists"]


def test_lint_micro_summary_v2_reports_invented_files_and_empty_summaries() -> None:
    summary = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-lint")
    bad_summary = replace(
        summary,
        recovery_summary="",
        knowledge_summary="",
        retrieval_summary="",
        files=["README.md", "invented.py"],
    )

    report = lint_micro_summary_v2(bad_summary, raw_bundle=_raw_bundle())

    assert report.ok is False
    assert [issue.code for issue in report.issues] == ["summary_not_empty", "no_new_files"]


def test_lint_micro_summary_v2_reports_invented_entities_and_missing_retrieval_keywords() -> None:
    summary = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-lint")
    bad_summary = replace(
        summary,
        retrieval_summary="generic session notes",
        entities=["ImaginaryVendor"],
    )

    report = lint_micro_summary_v2(bad_summary, raw_bundle=_raw_bundle())

    assert report.ok is False
    assert [issue.code for issue in report.issues] == ["no_new_entities", "retrieval_keywords_present"]


def test_lint_micro_summary_v2_reports_unresolved_questions_missing_from_open_questions() -> None:
    raw_bundle = {
        "session": {"id": "session-question", "source": "telegram", "title": "Question lint"},
        "messages": [
            {"id": 1, "role": "user", "content": "How should we route hybrid LLM summaries?"},
        ],
    }
    summary = build_micro_summary_v2(raw_bundle=raw_bundle, micro_id="micro-question")
    bad_summary = replace(summary, open_questions=[])

    report = lint_micro_summary_v2(bad_summary, raw_bundle=raw_bundle)

    assert report.ok is False
    assert [issue.code for issue in report.issues] == ["unresolved_question_detection"]


def test_lint_micro_summary_v2_reports_uncalibrated_confidence_values() -> None:
    summary = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-lint")
    assert summary.metadata is not None
    bad_summary = replace(
        summary,
        decisions=[EvidenceBackedText(text="Too certain", evidence_message_ids=[1], confidence=1.5)],
        metadata=replace(summary.metadata, confidence=-0.1),
    )

    report = lint_micro_summary_v2(bad_summary, raw_bundle=_raw_bundle())

    assert report.ok is False
    assert [issue.code for issue in report.issues] == ["confidence_calibrated", "confidence_calibrated"]


def test_lint_unit_summary_v2_accepts_grounded_heuristic_unit_summary() -> None:
    micro = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-lint")
    unit = build_unit_summary_v2(
        unit_id="unit-lint",
        session_id="session-lint",
        title="Summary lint",
        goal="Verify summary lint.",
        micro_summaries=[micro],
    )

    report = lint_unit_summary_v2(unit, micro_summaries=[micro])

    assert report.ok is True
    assert report.issues == []


def test_lint_unit_summary_v2_reports_unknown_micro_ids_and_invalid_evidence() -> None:
    micro = build_micro_summary_v2(raw_bundle=_raw_bundle(), micro_id="micro-lint")
    bad_unit = UnitSummaryV2(
        unit_id="unit-lint",
        session_id="session-lint",
        title="Summary lint",
        goal="Verify summary lint.",
        state="completed",
        decisions=[EvidenceBackedText(text="Invented evidence", evidence_message_ids=[999], confidence=0.5)],
        wiki_candidates=[EvidenceBackedText(text="No evidence", evidence_message_ids=[], confidence=0.5)],
        micro_ids=["micro-lint", "invented-micro"],
    )

    report = lint_unit_summary_v2(bad_unit, micro_summaries=[micro])

    assert report.ok is False
    assert [issue.code for issue in report.issues] == [
        "evidence_exists",
        "evidence_required",
        "micro_reference_exists",
    ]


@pytest.mark.parametrize(
    ("named", "grounded"),
    [
        ("C:/work/Viewer.exe", True),
        ("C:\\work\\Viewer.exe", True),
        ("viewer.exe", True),
        ("./src/app.vue", True),
        ("iewer.exe", False),
        ("app.vu", False),
        ("archive.dat", False),
        ("C:/other/Viewer.exe", False),
    ],
)
def test_files_are_checked_against_the_conversation_text(named: str, grounded: bool) -> None:
    raw_bundle = _raw_bundle()
    raw_bundle["messages"][0]["content"] += r" C:\work\Viewer.exe를 열고 src/app.vue, archive.dat.bak 확인"
    summary = replace(build_micro_summary_v2(raw_bundle=raw_bundle, micro_id="m"), files=[named])

    codes = [issue.code for issue in lint_micro_summary_v2(summary, raw_bundle=raw_bundle).issues]

    assert ("no_new_files" not in codes) is grounded
