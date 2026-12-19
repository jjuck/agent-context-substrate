from __future__ import annotations

from dataclasses import dataclass, replace
import math
import re
from typing import Any, Mapping

from .heuristic_metadata import extract_metadata_signals
from .heuristic_recovery import extract_recovery_fields
from .models import EvidenceBackedText, MicroSummaryV2, UnitSummaryV2
from .session_bundle import SessionBundle, resolve_session_bundle


@dataclass(frozen=True)
class SummaryLintIssue:
    code: str
    message: str
    field: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "field": self.field}


@dataclass(frozen=True)
class SummaryLintReport:
    issues: list[SummaryLintIssue]

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def issue_count(self) -> int:
        return len(self.issues)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "issue_count": self.issue_count,
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _bundle_message_ids(bundle: SessionBundle) -> set[int]:
    return {int(message.id) for message in bundle.messages}


def _bundle_text(bundle: SessionBundle) -> str:
    return "\n".join(message.content for message in bundle.messages)


def _bundle_raw_messages(bundle: SessionBundle) -> list[dict[str, Any]]:
    return [message.to_dict() for message in bundle.messages]


def _normalize_semantic_text(value: str) -> str:
    return " ".join(str(value).casefold().split())


def _confidence_issue(*, field: str, value: Any | None) -> SummaryLintIssue | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return SummaryLintIssue(
            code="confidence_calibrated",
            field=field,
            message=f"{field} confidence must be a numeric value between 0.0 and 1.0, got {value!r}",
        )
    confidence = float(value)
    if math.isfinite(confidence) and 0.0 <= confidence <= 1.0:
        return None
    return SummaryLintIssue(
        code="confidence_calibrated",
        field=field,
        message=f"{field} confidence must be between 0.0 and 1.0, got {value}",
    )


def _lint_confidence_items(items: list[EvidenceBackedText], *, field: str) -> list[SummaryLintIssue]:
    issues: list[SummaryLintIssue] = []
    for index, item in enumerate(items):
        issue = _confidence_issue(field=f"{field}[{index}]", value=item.confidence)
        if issue is not None:
            issues.append(issue)
    return issues


def _summary_metadata_confidence(summary: MicroSummaryV2 | UnitSummaryV2) -> float | None:
    if summary.metadata is None:
        return None
    return summary.metadata.confidence


def _missing_retrieval_keywords(summary: MicroSummaryV2, *, raw_text: str) -> list[str]:
    """Grounded keywords of the summary, when its retrieval summary contains none of them."""
    normalized_raw_text = _normalize_semantic_text(raw_text)
    expected_keywords = [
        keyword
        for keyword in [*summary.files, *summary.entities, *summary.concepts]
        if _normalize_semantic_text(keyword) in normalized_raw_text
    ]
    normalized_retrieval = _normalize_semantic_text(summary.retrieval_summary)
    if not normalized_retrieval:
        return []
    if not expected_keywords or any(_normalize_semantic_text(keyword) in normalized_retrieval for keyword in expected_keywords):
        return []
    return expected_keywords


def _lint_retrieval_keywords(summary: MicroSummaryV2, *, raw_text: str) -> list[SummaryLintIssue]:
    if not _missing_retrieval_keywords(summary, raw_text=raw_text):
        return []
    return [
        SummaryLintIssue(
            code="retrieval_keywords_present",
            field="retrieval_summary",
            message="retrieval_summary should include at least one grounded file, entity, or concept keyword.",
        )
    ]


def _normalize_path_text(value: str) -> str:
    return " ".join(re.sub(r"[\\/]+", "/", str(value)).casefold().split())


def _ungrounded_files(summary: MicroSummaryV2, *, bundle: SessionBundle) -> list[str]:
    """Files named nowhere in the conversation.

    The extracted file list covers only some extensions and messages, so the text decides.
    """
    source_files = set(extract_metadata_signals(_bundle_raw_messages(bundle)).files)
    text = _normalize_path_text(_bundle_text(bundle))
    return [path for path in summary.files if path not in source_files and not _names_file(text, path)]


def _names_file(normalized_text: str, file_path: str) -> bool:
    name = _normalize_path_text(file_path).removeprefix("./")
    # "a.py" is not named by "data.py" or "a.py.bak"; a Korean particle may follow the name.
    pattern = rf"(?<![a-z0-9_.-]){re.escape(name)}(?![a-z0-9_]|[.-][a-z0-9_])"
    return bool(name) and re.search(pattern, normalized_text) is not None


MAX_ADDED_KEYWORDS = 8


def repair_micro_summary(
    summary: MicroSummaryV2,
    *,
    raw_bundle: Mapping[str, Any] | SessionBundle,
) -> MicroSummaryV2:
    """Fix what code can fix, instead of losing the whole summary to lint.

    A decision, claim or action that cites no message of the conversation is left out, and so are
    made-up ids next to real ones. Made-up entries leave the file list; one that the summary text also mentions stays, so lint
    still rejects it. A retrieval summary without any grounded keyword gets them appended.
    """
    bundle = resolve_session_bundle(raw_bundle)
    valid_ids = _bundle_message_ids(bundle)
    summary = replace(
        summary,
        decisions=_with_real_evidence(summary.decisions, valid_ids),
        claims=_with_real_evidence(summary.claims, valid_ids),
        action_items=_with_real_evidence(summary.action_items, valid_ids),
    )
    invented = _ungrounded_files(summary, bundle=bundle)
    if invented:
        summary = _without_unmentioned_files(summary, invented)
    keywords = _missing_retrieval_keywords(summary, raw_text=_bundle_text(bundle))
    if keywords:
        added = ", ".join(list(dict.fromkeys(keywords))[:MAX_ADDED_KEYWORDS])
        summary = replace(summary, retrieval_summary=f"{summary.retrieval_summary.rstrip()} ({added})")
    return summary


def _with_real_evidence(items: list[EvidenceBackedText], valid_ids: set[int]) -> list[EvidenceBackedText]:
    cited = [(item, [number for number in item.evidence_message_ids if number in valid_ids]) for item in items]
    return [replace(item, evidence_message_ids=numbers) for item, numbers in cited if numbers]


def _without_unmentioned_files(summary: MicroSummaryV2, invented: list[str]) -> MicroSummaryV2:
    prose = _normalize_path_text(
        "\n".join(
            [
                summary.recovery_summary,
                summary.knowledge_summary,
                summary.retrieval_summary,
                summary.user_intent,
                summary.assistant_outcome,
                *(item.text for item in [*summary.decisions, *summary.claims, *summary.action_items]),
                *summary.open_questions,
            ]
        )
    )
    dropped = {path for path in invented if not _names_file(prose, path)}
    return replace(summary, files=[path for path in summary.files if path not in dropped])


def _lint_new_entities(summary: MicroSummaryV2, *, raw_text: str) -> list[SummaryLintIssue]:
    normalized_raw_text = _normalize_semantic_text(raw_text)
    invented_entities = [
        entity
        for entity in summary.entities
        if _normalize_semantic_text(entity) not in normalized_raw_text
    ]
    if not invented_entities:
        return []
    return [
        SummaryLintIssue(
            code="no_new_entities",
            field="entities",
            message=f"summary cites entities absent from raw bundle: {invented_entities}",
        )
    ]


def _lint_unresolved_questions(summary: MicroSummaryV2, *, bundle: SessionBundle) -> list[SummaryLintIssue]:
    expected_questions = extract_recovery_fields(_bundle_raw_messages(bundle)).follow_up_questions
    normalized_open_questions = {_normalize_semantic_text(question) for question in summary.open_questions}
    missing_questions = [
        question
        for question in expected_questions
        if _normalize_semantic_text(question) not in normalized_open_questions
    ]
    if not missing_questions:
        return []
    return [
        SummaryLintIssue(
            code="unresolved_question_detection",
            field="open_questions",
            message=f"unanswered trailing user questions missing from open_questions: {missing_questions}",
        )
    ]


def _lint_evidence_items(
    items: list[EvidenceBackedText],
    *,
    field: str,
    valid_message_ids: set[int],
) -> list[SummaryLintIssue]:
    issues: list[SummaryLintIssue] = []
    for item in items:
        if not item.evidence_message_ids:
            issues.append(
                SummaryLintIssue(
                    code="evidence_required",
                    field=field,
                    message=f"{field} item has no evidence_message_ids: {item.text}",
                )
            )
            continue
        unknown_ids = [message_id for message_id in item.evidence_message_ids if message_id not in valid_message_ids]
        if unknown_ids:
            issues.append(
                SummaryLintIssue(
                    code="evidence_exists",
                    field=field,
                    message=f"{field} item cites unknown message ids: {unknown_ids}",
                )
            )
    return issues


def lint_micro_summary_v2(
    summary: MicroSummaryV2,
    *,
    raw_bundle: Mapping[str, Any] | SessionBundle | None = None,
    session_bundle: Mapping[str, Any] | SessionBundle | None = None,
) -> SummaryLintReport:
    bundle = resolve_session_bundle(raw_bundle, session_bundle=session_bundle)
    valid_message_ids = _bundle_message_ids(bundle)
    issues: list[SummaryLintIssue] = []

    if not summary.recovery_summary.strip() or not summary.knowledge_summary.strip() or not summary.retrieval_summary.strip():
        issues.append(
            SummaryLintIssue(
                code="summary_not_empty",
                field="summary",
                message="recovery_summary, knowledge_summary, and retrieval_summary must be non-empty",
            )
        )

    for field, items in (
        ("decisions", summary.decisions),
        ("claims", summary.claims),
        ("action_items", summary.action_items),
    ):
        issues.extend(_lint_evidence_items(items, field=field, valid_message_ids=valid_message_ids))

    raw_text = _bundle_text(bundle)
    invented_files = _ungrounded_files(summary, bundle=bundle)
    if invented_files:
        issues.append(
            SummaryLintIssue(
                code="no_new_files",
                field="files",
                message=f"summary cites files absent from raw bundle: {invented_files}",
            )
        )

    issues.extend(_lint_new_entities(summary, raw_text=raw_text))
    issues.extend(_lint_retrieval_keywords(summary, raw_text=raw_text))
    issues.extend(_lint_unresolved_questions(summary, bundle=bundle))
    for field, items in (
        ("decisions", summary.decisions),
        ("claims", summary.claims),
        ("action_items", summary.action_items),
    ):
        issues.extend(_lint_confidence_items(items, field=field))
    metadata_confidence_issue = _confidence_issue(
        field="metadata.confidence",
        value=_summary_metadata_confidence(summary),
    )
    if metadata_confidence_issue is not None:
        issues.append(metadata_confidence_issue)

    return SummaryLintReport(issues=issues)


def lint_unit_summary_v2(summary: UnitSummaryV2, *, micro_summaries: list[MicroSummaryV2]) -> SummaryLintReport:
    valid_micro_ids = {micro.micro_id for micro in micro_summaries}
    valid_message_ids = {message_id for micro in micro_summaries for message_id in micro.message_ids}
    issues: list[SummaryLintIssue] = []

    if not summary.title.strip() or not summary.goal.strip() or not summary.state.strip():
        issues.append(
            SummaryLintIssue(
                code="summary_not_empty",
                field="unit",
                message="title, goal, and state must be non-empty",
            )
        )

    for field, items in (
        ("decisions", summary.decisions),
        ("wiki_candidates", summary.wiki_candidates),
    ):
        issues.extend(_lint_evidence_items(items, field=field, valid_message_ids=valid_message_ids))
        issues.extend(_lint_confidence_items(items, field=field))

    metadata_confidence_issue = _confidence_issue(
        field="metadata.confidence",
        value=_summary_metadata_confidence(summary),
    )
    if metadata_confidence_issue is not None:
        issues.append(metadata_confidence_issue)

    unknown_micro_ids = [micro_id for micro_id in summary.micro_ids if micro_id not in valid_micro_ids]
    if unknown_micro_ids:
        issues.append(
            SummaryLintIssue(
                code="micro_reference_exists",
                field="micro_ids",
                message=f"unit summary references unknown micro ids: {unknown_micro_ids}",
            )
        )

    return SummaryLintReport(issues=issues)
