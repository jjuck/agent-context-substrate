from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from . import episode_signals as signals
from .heuristic_composition import compose_recovery_summary
from .heuristic_metadata import (
    _dedupe_preserve_order,
    _select_messages_by_role,
    _select_raw_messages_by_role,
    _select_salient_messages,
    _strip_markdown,
    _truncate_text,
)

_SECTION_STOP_MARKERS = (
    "evidence",
    "proof",
    "verification",
    "verified",
    "tests",
    "test status",
    "commit",
    "current status",
    "status",
    "next candidate",
    "next step",
    "next steps",
    "검증",
    "테스트",
    "커밋",
    "현재 상태",
    "상태",
    "다음 후보",
    "다음 단계",
    "원하면",
)


@dataclass(frozen=True)
class HeuristicRecoveryFields:
    request: str | None
    outcome: str | None
    key_points: list[str]
    follow_up_questions: list[str]
    recovery_summary: str


def extract_recovery_fields(messages: list[dict[str, Any]]) -> HeuristicRecoveryFields:
    """Extract request/outcome/key-point fields used by recovery summaries."""

    # A Codex progress update can describe a hypothesis or an intended action.
    # Keep it in raw evidence, but never promote it to an outcome or decision.
    message_list = [
        row for row in messages if not (row.get("role") == "assistant" and row.get("phase") == "commentary")
    ]
    follow_up_questions = _extract_follow_up_questions(message_list)
    request = _extract_request(message_list, follow_up_questions)
    outcome = _extract_outcome(message_list)
    key_points = _extract_key_points(message_list)
    recovery_summary = compose_recovery_summary(
        messages=message_list,
        request=request,
        outcome=outcome,
        key_points=key_points,
        follow_up_questions=follow_up_questions,
    )
    return HeuristicRecoveryFields(
        request=request,
        outcome=outcome,
        key_points=key_points,
        follow_up_questions=follow_up_questions,
        recovery_summary=recovery_summary,
    )


def _extract_request(messages: list[dict[str, Any]], follow_up_questions: list[str] | None = None) -> str | None:
    user_messages = _select_messages_by_role(messages, "user")
    if not user_messages:
        return None
    trailing_questions = set(follow_up_questions or [])
    request_messages = [message for message in user_messages if message not in trailing_questions]
    if not request_messages:
        request_messages = user_messages
    return _truncate_text(" Then: ".join(request_messages[:2]), limit=220)


def _split_message_lines(text: str) -> list[str]:
    return [line.strip() for line in str(text).splitlines() if line.strip()]


def _is_list_line(text: str) -> bool:
    return bool(re.match(r"^(?:[-*]|\d+[.)])\s+", text))


def _should_stop_key_point_collection(text: str) -> bool:
    lowered = text.lower().rstrip(":")
    return any(lowered.startswith(marker) for marker in _SECTION_STOP_MARKERS)


def _extract_outcome(messages: list[dict[str, Any]]) -> str | None:
    assistant_messages = _select_raw_messages_by_role(messages, "assistant")
    for content in reversed(assistant_messages):
        for line in _split_message_lines(content):
            if _is_list_line(line):
                continue
            cleaned = _strip_markdown(line).rstrip(":")
            if cleaned:
                return _truncate_text(cleaned, limit=220)
        cleaned_content = _strip_markdown(content)
        if cleaned_content:
            return _truncate_text(cleaned_content, limit=220)
    return None


def _should_skip_key_point(text: str) -> bool:
    return text.lower().startswith(("즉,", "so ", "meaning "))


_DECISION_LABEL = re.compile(r"^(?:decision|결정)\s*[:：]\s*", re.I)
_UNDECIDED = re.compile(
    r"\b(?:tbd|undecided|tentative|deferred|proposed|proposal|draft|if|might|maybe|possibly)\b|"
    r"\b(?:retracted|withdrawn|superseded|cancelled|canceled|under review|to be decided|no longer)\b|"
    r"미정|미확정|잠정|보류|검토\s*중|가정|철회|취소|예시", re.I,
)


def _firm_decision(body: str) -> bool:
    return bool(
        body and re.search(r"\w", body) and not re.search(r"[?？]", body)
        and not signals.is_blocked(body)
        and not any(pattern.search(body) for pattern in (
            signals.TENTATIVE_DECISION, signals.PROPOSAL, signals.UNVERIFIED, signals.OPTIONAL,
            signals.EXAMPLE, signals.REFERENCE_ONLY, _UNDECIDED,
        ))
    )


def _extract_key_points(messages: list[dict[str, Any]], limit: int = 4) -> list[str]:
    assistant_messages = _select_raw_messages_by_role(messages, "assistant")
    last_role = next((row.get("role") for row in reversed(messages)
                      if row.get("role") in ("user", "assistant") and row.get("content")), None)
    points: list[str] = []
    decisions: list[str] = []
    for index, content in enumerate(assistant_messages):
        for line in signals.unquoted_lines(content):
            if not line:
                continue
            bullet = signals.LIST_ITEM.match(line)
            value = bullet[1].strip() if bullet else line
            normalized = _strip_markdown(value)
            if signals.EXAMPLE.match(normalized.lstrip("# ")) or (
                not bullet and _should_stop_key_point_collection(normalized.lstrip("# "))
            ):
                break
            if signals.CORRECTION.match(normalized):
                decisions.clear()
            if label := _DECISION_LABEL.match(normalized):
                # A later response can retract an earlier heading. Keep only explicit
                # declarations in the final response, with their qualifiers intact.
                if (last_role == "assistant" and index == len(assistant_messages) - 1
                        and len(normalized) <= 160 and not value.lstrip("*").startswith("`")
                        and _firm_decision(normalized[label.end():])):
                    decisions.append(normalized)
                continue
            if not bullet or not normalized or _should_skip_key_point(normalized):
                continue
            points.append(_truncate_text(normalized, limit=160))
    return _dedupe_preserve_order(decisions + points)[:limit]


def _extract_follow_up_questions(messages: list[dict[str, Any]]) -> list[str]:
    salient_messages = _select_salient_messages(messages)
    if not salient_messages:
        return []
    last_message = salient_messages[-1]
    if last_message["role"] != "user":
        return []
    question = _truncate_text(last_message["content"], limit=220)
    if not question:
        return []
    if "?" not in question and "？" not in question:
        return []
    return [question]
