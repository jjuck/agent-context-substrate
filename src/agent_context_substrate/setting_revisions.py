"""Recognize narrow, evidence-bearing setting assignments in English and Korean."""

from __future__ import annotations

import re
from dataclasses import dataclass


_WORD = r"[a-zA-Z0-9_]+(?:[.'’/-][a-zA-Z0-9_]+)*"
_PHRASE = rf"{_WORD}(?:\s+{_WORD})*?"
_PREFIX = rf"(?:(?:for|in)\s+(?P<prefix_scope>{_PHRASE}),\s*)?"
_SUFFIX = rf"(?:\s+(?:for|in)\s+(?P<suffix_scope>{_PHRASE}))?"
_EN_SET = re.compile(
    rf"{_PREFIX}(?:please\s+)?set\s+(?P<subject>{_PHRASE})\s+to\s+(?P<value>.+?){_SUFFIX}[.!]?", re.I,
)
_EN_REPORT = re.compile(
    rf"{_PREFIX}(?P<subject>{_PHRASE})\s+(?:was|is|has been)\s+set\s+to\s+(?P<value>.+?){_SUFFIX}[.!]?", re.I,
)
_KO_WORD = r"\w+(?:[.'’/-]\w+)*"
_KO_SUBJECT = rf"{_KO_WORD}(?:\s+{_KO_WORD})*?"
_KO_SET = re.compile(
    rf"(?P<subject>{_KO_SUBJECT})[을를은는]\s+(?P<value>.+?)으?로\s+"
    r"설정(?:해\s*(?:주세요|주십시오|줘요|줘)|하세요|합시다)[.!。！]?",
)
_KO_REPORT = re.compile(
    rf"(?P<subject>{_KO_SUBJECT})[을를은는]\s+(?P<value>.+?)으?로\s+설정(?:했습니다|했어요)[.!。！]?",
)
_INLINE_IDENTIFIER = re.compile(r"`([\w./-]+)`")
_SUBJECT_SCOPE = re.compile(r"(.+?)\s+(?:for|in)\s+(.+)", re.I)
_SELECT_TARGET = re.compile(rf"(?:work on|switch to|select) (?:the )?({_PHRASE})[.!]?", re.I)
_TARGET_CONFIRMED = re.compile(
    rf"(?:(?:the )?({_PHRASE}) (?:is |was )?selected|(?:switched to|working on) (?:the )?({_PHRASE}))[.!]?",
    re.I,
)
_SELECT_TARGET_KO = re.compile(
    rf"({_KO_SUBJECT})(?:으?로\s*전환|[을를]\s*선택)(?:해\s*(?:주세요|줘요|줘)|하세요)[.!。]?",
)
_TARGET_CONFIRMED_KO = re.compile(rf"({_KO_SUBJECT})(?:으?로\s*전환|[을를]\s*선택)(?:했습니다|했어요)[.!。]?")
_FAILED_PREFIX = re.compile(r"^(?:(?:I|we) )?(?:could not|couldn't|did not|failed to|cannot|can't) (set .+)$", re.I)
_FAILED_KO = re.compile(r"설정하지\s*(?:못|않)(?:했습니다|했어요|았습니다|았어요)[.!。]?$")
_REVERSED = re.compile(
    r"(?:[.。]\s+|,\s+but\s+)(?:(?:the |this )?(?:update|change|operation|attempt|deployment) "
    r"(?:failed|was (?:rolled back|reverted|rejected))|(?:it )?was (?:rolled back|reverted)|"
    r"(?:하지만\s*)?(?:변경|적용|작업|업데이트)(?:에|은|이)?\s*실패했습니다|"
    r"(?:변경을\s*)?(?:원복|롤백)했습니다)[.!。]?$", re.I,
)
_CONFIRMATION = re.compile(
    r"(?<=[.。])\s+(?:(?:we |I )?verified the setting|(?:the )?setting (?:was )?verified|"
    r"설정값을\s*(?:다시\s*)?확인했습니다)[.!。]?$", re.I,
)
_NUMBER = re.compile(r"(?P<value>[+-]?\d+(?:\.\d+)?)(?:\s*(?P<unit>[%°a-zA-Z가-힣][%°a-zA-Z가-힣/]*))?")
_LABEL = re.compile(r"[a-zA-Z가-힣]\w*(?:[.-]\w+)*")
_VAGUE_SUBJECTS = frozenset({"it", "this", "that", "them", "value", "mode", "setting", "limit", "그것", "이것", "값", "그 값"})
_TEMPORARY_SCOPE = re.compile(r"^\d|\b(?:seconds?|minutes?|hours?|days?|weeks?)\b", re.I)
_HISTORICAL_SETTING_KO = re.compile(r"(?:지난(?:주|달|번)|예전|과거|이전\s*(?:작업|테스트|버전)|어제)")
_PAST_SETTING_KO = re.compile(r"(?:설정|지정|고정)(?:했(?:었)?(?:습니다|어요)|해\s*뒀(?:습니다|어요))[.!。]?$")
_NONCONFIRMING_REPORT = re.compile(
    r"\b(?:failed|unable|expected|intended|simulated|example|planned|reverted|rolled back)\b|"
    r"^(?:it (?:seems|appears)|as far as|according to|i (?:think|believe|assume))\b|"
    r"(?:실패했|실패하였|실패로\s*끝났|원복했|롤백했|예상했|기대했|예시에서는)", re.I,
)
_QUALIFIED = re.compile(
    r"\b(?:if|unless|once|when|until|while|during|after|before|except|only|temporarily|temporary|"
    r"previously|earlier|yesterday|last|currently|now|today|tomorrow|hypothetical|maybe|consider|plan|not|never|again|"
    r"instead|this (?:test|run)|next (?:test|run|week|month|release))\b|"
    r"(?:지난(?:주|달|번)|다음(?:주|달|번)|오늘|내일|예전|이전\s*작업|가정|검토|계획|동안만|임시|일시\s*적|"
    r"한시\s*적|전까지|이후에|지\s*않|지\s*마)",
    re.I,
)


@dataclass(frozen=True)
class SettingAssignment:
    subject: str
    scope: str
    unit: str
    value: str
    value_kind: str

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.subject, self.scope, self.unit

    def supersedes(self, earlier: SettingAssignment) -> bool:
        return self.identity == earlier.identity and self.value_kind == earlier.value_kind and self.value != earlier.value


def parse_setting_assignment(text: str, *, allow_report: bool = False) -> SettingAssignment | None:
    """Accept a standalone explicit assignment. The caller supplies surrounding scope."""
    clause = text.strip()
    if allow_report and len(clause) <= 320:
        clause = _CONFIRMATION.sub("", clause)
    if len(clause) > 320 or "\n" in clause or _QUALIFIED.search(clause):
        return None
    clause = _INLINE_IDENTIFIER.sub(r"\1", clause)
    match = _EN_SET.fullmatch(clause) or _KO_SET.fullmatch(clause)
    if match is None and allow_report and not _NONCONFIRMING_REPORT.search(clause):
        match = _EN_REPORT.fullmatch(clause) or _KO_REPORT.fullmatch(clause)
    if match is None:
        return None
    fields = match.groupdict()
    subject = " ".join(fields["subject"].split())
    subject = re.sub(r"^(?:the |an |a )", "", subject, flags=re.I)
    prefix, suffix = fields.get("prefix_scope"), fields.get("suffix_scope")
    if prefix and suffix:
        return None
    scope = " ".join((prefix or suffix or "").split())
    # A report may move the request's trailing qualifier ahead of "was set".
    if not scope and (qualified := _SUBJECT_SCOPE.fullmatch(subject)):
        subject, scope = qualified.groups()
    if subject.casefold() in _VAGUE_SUBJECTS or _TEMPORARY_SCOPE.search(scope):
        return None
    value = fields["value"].strip()
    if number := _NUMBER.fullmatch(value):
        return SettingAssignment(subject, scope, number["unit"] or "", number["value"], "number")
    if _LABEL.fullmatch(value):
        return SettingAssignment(subject, scope, "", value, "label")
    return None


def is_historical_setting_mention(text: str) -> bool:
    """Recognize an explicit Korean reference to a previously set value."""
    return bool(_HISTORICAL_SETTING_KO.search(text) and _PAST_SETTING_KO.search(text.strip()))


def confirmed_assignment(text: str, requested: SettingAssignment) -> bool:
    """An affirmative report matching the directive, never an echoed command."""
    return (parse_setting_assignment(text, allow_report=True) == requested
            and parse_setting_assignment(_CONFIRMATION.sub("", text.strip())) is None)


def failed_assignment(text: str, requested: SettingAssignment) -> bool:
    """Require the denial or rollback to refer to this exact requested setting."""
    text = text.strip()
    if len(text) > 480:
        return False
    if failed := _FAILED_PREFIX.fullmatch(text):
        return parse_setting_assignment(failed[1]) == requested
    if _FAILED_KO.search(text):
        return parse_setting_assignment(_FAILED_KO.sub("설정했습니다", text), allow_report=True) == requested
    if reverted := _REVERSED.search(text):
        return parse_setting_assignment(text[:reverted.start()], allow_report=True) == requested
    return False


def selected_target(request: str, answer: str) -> str:
    """Only carry over a target named in both parts of the previous turn."""
    if len(request) > 160 or len(answer) > 160:
        return ""
    selected = _SELECT_TARGET.fullmatch(request.strip())
    if selected and (confirmed := _TARGET_CONFIRMED.fullmatch(answer.strip())):
        target = selected[1].casefold()
        if target == (confirmed[1] or confirmed[2]).casefold():
            return target
    if (selected := _SELECT_TARGET_KO.fullmatch(request.strip())) and (
        confirmed := _TARGET_CONFIRMED_KO.fullmatch(answer.strip())
    ) and selected[1] == confirmed[1]:
        return selected[1]
    return ""
