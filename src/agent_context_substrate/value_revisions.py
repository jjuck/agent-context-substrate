"""Displace a reported value only with a scoped, affirmative replacement."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re

from .evidence_scope import qualifiers
from .question_signals import subject_names
from .task_evidence import Observation, different_subjects, shift


_VALUE = re.compile(
    r"(?P<clock>(?<![\w:])(?:[01]?\d|2[0-3]):[0-5]\d(?:\s*[ap]\.?m\.?)?(?![\d:]))"
    r"|(?P<percent>(?<![\w.])\d+(?:\.\d+)?\s*(?:%|퍼센트|percent\b))"
    r"|(?P<label>(?<![\w-])[A-Za-z]{1,12}[-_]\d{1,12}[A-Za-z]?)"
    r"(?=(?:입니다|이에요|예요|으로|에서|[은는을를이가로])?(?![\w-]))",
    re.I,
)
_CLAUSE = re.compile(r"[\n;]+|(?<=[.。!?])\s+(?=[A-Z가-힣])")
_SCHEDULE_TAIL = re.compile(
    r"on (?:weekdays|weekends|mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|sundays?)\.?$",
    re.I,
)
_UPDATE = re.compile(
    r"\b(?:changed|moved|updated|replaced|raised|lowered|reduced|increased|switched|reset)\b|"
    r"(?:교체|변경|수정|정정|조정|갱신)(?:했|됐|되었습니다|하였)|"
    r"바꿨|바꿔서|낮췄|내렸|올렸|늘렸|줄였|최종\s*승인(?:했|됐)", re.I,
)
_SCHEDULE = re.compile(
    r"\b(?:clear|clos|send|upload|start|stop|expir|collect|open|dispatch|run|deliver)\w*\b|"
    r"보내|전송|업로드|시작|종료|만료|마감|수거|개시", re.I,
)
_NOW = re.compile(r"\bnow\b|현재|이제|지금", re.I)
_UNCONFIRMED = re.compile(
    r"\b(?:if|unless|would|could|should|might|maybe|will|plan(?:ned)?|propos\w*|expected|example|hypothetical|"
    r"failed|aborted|reverted|pending|trial|temporary|tomorrow|rejected|not|never)\b|rolled\s+back|"
    r"예시|가정|가령|검토|예정|예상|제안|조건부|일시적|임시로|내일|"
    r"하지\s*(?:않|못)|안\s*(?:했|됐)|원복|롤백|실패|보류|취소",
    re.I,
)
_ROLLBACK = re.compile(
    r"\b(?:failed|reverted|rejected|rolled back|undone|(?:was|were) not (?:applied|implemented|deployed)|"
    r"did not apply)\b|실패|원복|롤백|반려|적용(?:하지|되지)\s*않", re.I,
)
_CHANGE_REFERENCE = re.compile(
    r"\b(?:the|this|that|requested|previous)\s+(?:(?:new|current)\s+)?"
    r"(?:change|update|replacement|adjustment|setting|value)\b|"
    r"(?:이번|해당|이|그|기존)\s*(?:변경|수정|조정|교체|설정|값|수치)", re.I,
)
_LIMITED = re.compile(
    r"\b(?:only|solely)\s+(?:if|when|while|during|under|for)\b|\b(?:as long as|unless)\b|"
    r"(?:경우|동안|상태|때|점검\s*중)(?:에)?만|조건부", re.I,
)
_DOCUMENT_ONLY = re.compile(
    r"\b(?:only|just)\s+(?:the\s+)?(?:printed|written|displayed|manual|documentation|labels?|notes?|text)\b|"
    r"\b(?:manual|documentation|display|label|text)\s+(?:only|alone)\b|"
    r"(?:문서|설명서|매뉴얼|표기|표시|화면|인쇄물)(?:에[서]?|이|가|은|는|을|를)?만", re.I,
)
_LATER_EFFECT = re.compile(
    r"\b(?:takes? effect|effective|applies?|starts?)\s+(?:on\s+)?"
    r"(?:next\b|tomorrow\b|after\b|once\b)|"
    r"(?:내일|차주|다음\s*(?:주|달|[월화수목금토일]요일))"
    r"(?:부터|에|부터만)\s*(?:적용|시행|반영)", re.I,
)
_EXAMPLE = re.compile(
    r"\b(?:example|sample output|mock result|hypothetical|illustration)\b|예시|가정|가령", re.I,
)
_THRESHOLD = re.compile(r"\b(?:threshold|limit|cutoff|setpoint)\b|기준|임계|한도", re.I)
_SAMPLE_FIELD = re.compile(
    r"\b(?:sample|swatch|specimen|model|part|serial|reference|colour|color|variant)\b|"
    r"견본|모델|형번|품번|일련번호|표본|색상", re.I,
)
_APPROVER = re.compile(r"(?<![가-힣])([가-힣]{2,24})\s+(?:담당자|검수팀|승인팀|책임자)(?![가-힣]{2})")
_REJECTED_VARIANT = re.compile(
    r"(?:기존|이전|종전)\s+([가-힣]{2,24}?)(?:[은는을를])?\s+"
    r"(?:(?:추진|진행|사용|적용)하지\s*마|쓰지\s*마|폐기|중단)",
)
_REFERENCE_SUFFIX = re.compile(r"(?<=[가-힣]{2})(?:에도|에서|으로|[의을를은는와과에])$")
_FINAL_APPROVAL = re.compile(r"최종\s*승인(?:했|됐)")
_REPLACED_REFERENCE = re.compile(r"(?:번호|코드)(?:[을를이가])?[^\n.!?;]{0,24}교체(?:했|됐|하였)")
_QUERY_KIND = {
    "clock": re.compile(
        r"시각|언제|몇\s*시|\b(?:when|what time|schedule|cutoff|(?:opening|closing|start|end|dispatch) time)\b", re.I,
    ),
    "percent": re.compile(r"%|퍼센트|비율|임계|기준|\b(?:percent|percentage|threshold|rate)\b", re.I),
    "label": re.compile(r"번호|견본|코드|형번|품번|\b(?:code|number|swatch|label|model|specimen)\b", re.I),
}
_ENVIRONMENT = (
    re.compile(r"\b(?:live|prod(?:uction)?)\b|운영|실환경|실서비스|실기기|실제", re.I),
    re.compile(r"\b(?:staging|preprod(?:uction)?)\b|스테이징", re.I),
    re.compile(r"\b(?:sandbox|simulat\w*|mock\w*|test (?:system|unit|environment))\b|"
               r"샌드박스|시뮬레이터|시뮬레이션|모의|가상|시험\s*환경", re.I),
)
_POSITION = re.compile(
    r"\b(?:north|south|east|west|left|right|upper|lower|primary|secondary|backup|spare|"
    r"weekdays?|weekends?|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"utc|gmt|kst|jst|cet|cest|pst|pdt|cst|cdt|est|edt)\b|"
    r"\d+\s*(?:층|호기|채널)|지하|좌측|우측|예비|본선|입구|출구", re.I,
)
_DEVICE = re.compile(
    r"\b(?:device|unit|slot|rack|gate|lane|room|kiosk|sensor|logger)\s+(?:[A-Z]\d*|\d+)\b"
    r"|(?:[A-Za-z]+[-_]\d+)[가-힣]?(?:\s*(?:단말|장비|센서|호기))"
    r"|(?<!\d)\d+\s*(?:호기?|번째|번(?!째|역|시도)|층|채널)",
    re.I,
)
_OTHER_SCOPE = re.compile(r"말고|손대지|제외|\b(?:except|ignore|exclude|leave .* unchanged)\b", re.I)
_NON_VALUE_INTENT = re.compile(
    r"변경\s*이력|어떻게|왜|원인|이유|남은\s*작업|\b(?:how|why|history|reason|what remains|next steps?)\b",
    re.I,
)
_WORD = re.compile(r"[a-z]+(?:[-_][a-z0-9]+)*|[가-힣]+")
_PARTICLE = re.compile(r"(?:에서는|에서|으로|에게|이며|[은는을를의이가에])$")
_REPORT_END = re.compile(r"(?:입니다|이에요|예요|(?:했|됐)(?:어요|습니다))$")
_AFTER_VALUE = re.compile(
    r"\s+and\s+(?:(?:i|we)\s+)?(?:watched|verified|confirmed|saw|observed|checked)\b.*$", re.I,
)
_IGNORE = frozenset("""
    i we the a an its it this that are is was were has have been be at in for to on as and of now
    previously earlier old new live production local time from change changed moved updated set adjusted
    replaced raised lowered reduced increased switched reset
    이전 기존 종전 현재 이제 지금 새로 기준 알림 임계 승인 최종 설정 변경 수정 정정 교체 로 으로
    입니다 이에요 예요 했어요 낮췄어요 올렸어요 내렸어요 줄였어요 늘렸어요 바꿨어요 변경했어요
""".split())


@dataclass(frozen=True)
class _Claim:
    row: Observation
    kind: str
    value: str
    words: tuple[str, ...]
    positions: frozenset[str]
    coordinates: frozenset[str]
    environment: frozenset[int]
    qualifiers: frozenset[str]
    changed: bool
    replaces: str | None


def _words(text: str) -> tuple[str, ...]:
    values = []
    for raw in _WORD.findall(text.casefold()):
        if raw in _IGNORE or _UPDATE.fullmatch(raw):
            continue
        if ord(raw[0]) > 127:
            word = _PARTICLE.sub("", _REPORT_END.sub("", raw))
        else:
            word = raw.removesuffix("s") if len(raw) >= 5 else raw
        if (len(word) >= 2 or re.fullmatch("[가-힣]", word)) and word not in _IGNORE:
            values.append(word)
    return tuple(values)


def _affirmative(clause: str, kind: str) -> bool:
    return not _UNCONFIRMED.search(clause) and (
        bool(_UPDATE.search(clause))
        or (kind == "clock" and bool(_NOW.search(clause) and _SCHEDULE.search(clause)))
    )


def may_replace_value(row: Observation) -> bool:
    """Cheap guard for callers that otherwise skip revision comparison."""
    text = row.original or row.body
    return bool(row.answer and row.stamp is not None and len(text) <= 720 and (
        _UPDATE.search(text) or _NOW.search(text)
    ) and _VALUE.search(row.body))


def _assignment(text: str, matches: list[re.Match[str]]) -> tuple[re.Match[str], re.Match[str] | None] | None:
    if len(matches) == 1:
        return matches[0], None
    if len(matches) != 2 or matches[0].lastgroup != matches[1].lastgroup or not _UPDATE.search(text):
        return None
    old, new = matches
    between = text[old.end():new.start()]
    if (
        re.search(r"\bfrom\s*$", text[:old.start()], re.I) and re.fullmatch(r"\s+to\s+", between, re.I)
        or re.fullmatch(r"\s*(?:에서|부터)\s*", between) and re.match(r"\s*(?:으로|로)", text[new.end():])
    ):
        return new, old
    return None


def _statement(row: Observation, value: re.Match[str]) -> tuple[str, str, str | None]:
    """Read the matching source clause without granting its neighbours authority."""
    raw = row.original or row.body
    clauses = _CLAUSE.split(raw)
    candidates = []
    for i, clause in enumerate(clauses):
        if value.group().strip() not in clause:
            continue
        if i + 1 < len(clauses) and _SCHEDULE_TAIL.fullmatch(clauses[i + 1].strip()):
            # Extractive summaries may split a clock from its trailing
            # schedule restriction at the period in a.m. or p.m.
            clause += " " + clauses[i + 1].strip()
        matches = [m for m in _VALUE.finditer(clause) if m.lastgroup == value.lastgroup]
        if (assignment := _assignment(clause, matches)) is None:
            continue
        current, previous = assignment
        if current.group().strip() == value.group().strip():
            start = previous.start() if previous else current.start()
            title = _AFTER_VALUE.sub("", clause[:start] + " " + clause[current.end():])
            replaces = _normalize_value(value.lastgroup, previous.group()) if previous else None
            candidates.append((clause, title, replaces))
    if len(candidates) == 1:
        return candidates[0]
    focused = [pair for pair in candidates if pair[0].rstrip(".") in row.body]
    return focused[0] if len(focused) == 1 else ("", "", None)


def _blocked_change(raw: str, request: str, words: tuple[str, ...]) -> bool:
    for context in (raw, request):
        if any(pattern.search(context) for pattern in (_LIMITED, _DOCUMENT_ONLY, _LATER_EFFECT)):
            return True
    if _EXAMPLE.search(raw):
        return True
    for clause in _CLAUSE.split(raw):
        if not _ROLLBACK.search(clause):
            continue
        subject = set(_words(_ROLLBACK.sub("", clause)))
        if _CHANGE_REFERENCE.search(clause) or not subject or len(subject.intersection(words)) >= 2:
            return True
    return False


def _claim(row: Observation, asked: set[str]) -> _Claim | None:
    if not row.answer or row.stamp is None or len(row.original or row.body) > 720:
        return None
    matches = list(_VALUE.finditer(row.body))
    if (assignment := _assignment(row.body, matches)) is None:
        return None
    match, _ = assignment
    kind = match.lastgroup
    if kind not in asked:
        return None
    clause, title, replaces = _statement(row, match)
    if not clause or _UNCONFIRMED.search(clause) or clause.rstrip().endswith(("?", "？")):
        return None
    if kind == "percent" and not _THRESHOLD.search(clause + " " + row.request):
        return None
    if kind == "label" and not _SAMPLE_FIELD.search(clause):
        return None
    words = _words(title)
    if len(words) < 3:
        return None
    raw = row.original or row.body
    request = " ".join(text for text in _CLAUSE.split(row.request) if not _OTHER_SCOPE.search(text))
    environment = frozenset(i for i, pattern in enumerate(_ENVIRONMENT) if pattern.search(raw + " " + request))
    changed = _affirmative(clause, kind) and not _blocked_change(raw, row.request, words)
    coordinates = frozenset(re.sub(r"\s+", "", term.casefold()) for term in _DEVICE.findall(title + " " + request))
    return _Claim(row, kind, _normalize_value(kind, match.group()), words,
                  frozenset(re.sub(r"\s", "", term.casefold()).removesuffix("s")
                            for term in _POSITION.findall(clause + " " + request)),
                  coordinates, environment, qualifiers(clause) or qualifiers(row.request), changed, replaces)


def _normalize_value(kind: str, value: str) -> str:
    if kind == "percent":
        whole, _, fraction = re.match(r"\d+(?:\.\d+)?", value)[0].partition(".")
        return ".".join(part for part in (whole.lstrip("0") or "0", fraction.rstrip("0")) if part)
    if kind == "clock":
        clock = re.sub(r"[.\s]", "", value).casefold()
        hour, minute, half = re.fullmatch(r"(\d+):(\d+)(am|pm)?", clock).groups()
        number = int(hour)
        if half:
            if not 1 <= number <= 12:
                return clock
            number = number % 12 + 12 * (half == "pm")
        return f"{number}:{minute}"
    return value.casefold()


def _reference_terms(text: str) -> set[str]:
    """Do not count the field itself or the generic words for number and code."""
    words = (_REFERENCE_SUFFIX.sub("", token) for token in _WORD.findall(text))
    return {
        word for word in words if len(word) >= 2 and not _SAMPLE_FIELD.fullmatch(word)
        and word not in _IGNORE and word not in {"번호", "코드", "같은", "해당", "모두", "이번"}
    }


def _variant_context(text: str, owner: str, variant: str) -> tuple[str, ...]:
    """The words identifying the work between its owner and its named variant."""
    words = _words(text)
    if owner not in words or variant not in words:
        return ()
    start = words.index(owner)
    stop = words.index(variant)
    return tuple("책자" if word == "소책자" else word for word in words[start + 1:stop])


def _same_scope(older: _Claim, newer: _Claim) -> bool:
    if (older.positions != newer.positions or older.qualifiers != newer.qualifiers
            or older.coordinates != newer.coordinates or older.row.setting_target != newer.row.setting_target):
        return False
    # A production report need not repeat that it is live in every turn.
    # An explicitly isolated environment must match on both sides.
    environments = older.environment | newer.environment
    return len(environments) <= 1 and (environments <= {0} or older.environment == newer.environment)


def _same_subject(older: _Claim, newer: _Claim, query: str) -> bool:
    if (different_subjects(older.row.request, newer.row.request)
            or different_subjects(older.row.body, newer.row.body)):
        return False
    old_names = {name.casefold() for name in subject_names(older.row.request)}
    new_names = {name.casefold() for name in subject_names(newer.row.request)}
    if old_names and new_names and old_names.isdisjoint(new_names):
        return False
    shared = set(older.words) & set(newer.words)
    if len(shared & set(_words(query))) < 2:
        return False
    if older.words == newer.words:
        return True
    # A schedule can move its weekday label or omit an adjective from a
    # long, otherwise verbatim device/action reference. Require a named
    # position and an ordered match of all but one of those words.
    if (older.kind != "clock" or not older.positions or len(shared) < 6
            or (set(older.words) - shared and set(newer.words) - shared)):
        return False
    if not _SCHEDULE.search(" ".join(shared)):
        return False
    return (
        max(len(older.words), len(newer.words)) <= len(shared) + 1
        and tuple(word for word in older.words if word in shared and not _POSITION.fullmatch(word))
        == tuple(word for word in newer.words if word in shared and not _POSITION.fullmatch(word))
    )


def _variant_link(older: _Claim, newer: _Claim, query: str) -> tuple[str, str] | None:
    """A new sign-off may omit the work's full name, but not its identity.

    Require the withdrawn variant from the request, same owner and field,
    plus two independently named references updated with the new number.
    Avoid inferring an association solely from the shape of a code.
    """
    if older.kind != "label":
        return None
    old_text = older.row.original or older.row.body
    new_text = newer.row.original or newer.row.body
    requests = _REJECTED_VARIANT.findall(newer.row.request)
    if len(requests) != 1 or not _FINAL_APPROVAL.search(newer.row.body):
        return None
    variant = requests[0]
    approval = _APPROVER.search(newer.row.body)
    if not approval or not re.match(
        rf"[가이는]?\s+{re.escape(variant)}(?:[을를이가은는]|\s)", newer.row.body[approval.end():],
    ):
        return None
    owner = approval[1]
    old_scope = _variant_context(older.row.body, owner, variant)
    wanted = _variant_context(query, owner, variant)
    if len(old_scope) < 2 or len(wanted) < 2 or old_scope[-1] != wanted[-1]:
        return None
    # If the new request explicitly names a deliverable, its qualifiers
    # must agree with both the original and the question.
    for clause in _CLAUSE.split(newer.row.request + "\n" + new_text):
        words = _words(clause)
        for i, word in enumerate(words):
            if word == old_scope[-1] and set(words[max(0, i - 3):i]) - (set(old_scope) & set(wanted) | {owner}):
                return None
    if not (set(_SAMPLE_FIELD.findall(older.row.body)) & set(_SAMPLE_FIELD.findall(newer.row.body))):
        return None
    for clause in _CLAUSE.split(new_text):
        if replaced := _REPLACED_REFERENCE.search(clause):
            references = _reference_terms(clause[:replaced.start()]) - {owner, variant}
            if len(references & _reference_terms(old_text)) >= 2:
                return owner, variant
    return None


def superseded_values(
    rows: list[Observation], query: str, *, related: Callable[[Observation, Observation], bool],
) -> set[int]:
    """Return the indices of earlier answers with an unambiguous revised value.

    The caller invokes this only for present-state search and retains historical,
    comparison and explicitly alternative requests on its normal path.
    """
    asked = {kind for kind, pattern in _QUERY_KIND.items() if pattern.search(query)}
    if not asked or _NON_VALUE_INTENT.search(query) or not any(may_replace_value(row) for row in rows):
        return set()
    claims = [claim for row in rows if (claim := _claim(row, asked)) is not None]
    excluded = set()
    for new in claims:
        if not new.changed:
            continue
        variants = []
        for old in claims:
            prior, current = old.row, new.row
            if (prior.stamp is None or current.stamp is None or prior.stamp >= current.stamp
                    or (prior.source == current.source and prior.order and current.order and prior.order >= current.order)
                    or old.kind != new.kind or old.value == new.value
                    or (new.replaces is not None and old.value != new.replaces)):
                continue
            if not (_same_scope(old, new) and shift(prior.body, prior.request) == shift(current.body, current.request)):
                continue
            if _same_subject(old, new, query) and related(prior, current):
                excluded.add(prior.index)
            elif (link := _variant_link(old, new, query)) and related(prior, current):
                variants.append((prior, link))
        # An abbreviated sign-off must not resolve competing owners of the
        # same variant, even inside one workspace.
        if len(variants) == 1:
            prior, link = variants[0]
            if _variant_context(prior.body, *link) == _variant_context(query, *link):
                excluded.add(prior.index)
    # The standalone original request can expand to the very answer just
    # retired. Match only the immediately preceding, identical request.
    requests = {(row.source, row.order - 1, row.request) for row in rows if row.index in excluded and row.order > 1}
    excluded.update(
        row.index for row in rows if not row.answer and row.body == row.request
        and (row.source, row.order, row.request) in requests
    )
    return excluded
