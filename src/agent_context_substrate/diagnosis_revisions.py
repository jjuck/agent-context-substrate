"""Suppress an earlier diagnosis only when a later answer explicitly retracts it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re

from .evidence_scope import qualifiers
from .question_signals import subject_names
from .task_evidence import Observation, shift


_CLAUSES = re.compile(r"[\n;]+|(?<=[.?!。])\s+")
_EN_NOTE = r"(?:diagnosis|hypothesis|theory|assumption|explanation|note|recommendation)"
_EN_WITHDRAWAL = r"(?:wrong|incorrect|mistaken|false|ruled out|disproved|disproven|withdrawn|retracted)"
_KO_NOTE = r"(?:가설|진단|추정|판단|설명|메모|안내|권고)"
_KO_WITHDRAWAL = (
    r"(?:폐기|철회|취소|정정|배제)(?:했|하였|됐|되었|합니다|했습니다|해요|됩니다|됨)|"
    r"틀렸(?:습니다|어요|다)|아니었(?:습니다|어요|다)"
)
_RETIREMENTS = tuple(re.compile(pattern, re.I) for pattern in (
    rf"^(?:(?:the|our|my|earlier|previous|initial|first)\s+)*(?P<claim>.+?)\s+{_EN_NOTE}\s+"
    rf"(?:is|was|were|has been|turned out to be)\s+{_EN_WITHDRAWAL}\s*[.。]?$",
    rf"^(?:(?:switched|revised|our|my|the|initial|first|earlier|previous)\s+)*{_EN_NOTE}\s+"
    rf"(?:of|that|about|naming)\s+(?P<claim>.+?)\s+(?:is|was|were|has been)\s+{_EN_WITHDRAWAL}\s*[.。]?$",
    rf"^(?:(?:i|we)\s+)?(?:retract(?:ed)?|withdr(?:aw|ew)|ruled out)\s+"
    rf"(?:(?:the|my|our|previous|earlier|initial)\s+)*(?:{_EN_NOTE}\s+(?:of|that|about)\s+)?"
    rf"(?P<claim>.+?)(?:\s+{_EN_NOTE}|\s+as (?:the |a )?(?:root )?cause)\s*[.。]?$",
    r"^(?:(?:the|initial|earlier|previous)\s+)*(?P<claim>.+?)\s+"
    r"(?:is|was|were)\s+not\s+(?:the|a)\s+(?:root\s+)?cause[.。]?$",
    rf"^(?:(?:맨\s*처음|앞서|기존|이전|당초|제가|재?검증에서|재확인\s*결과)\s*"
    rf"(?:적은|쓴|내린|제안한)?\s*)*"
    rf"(?P<claim>.+?)(?:(?:이라고|라고|이라|라|으로|로)\s*(?:봤던|적은|본)|이라는|라는|"
    rf"(?:을|를)\s*(?:쓰라는|사용하라는)|(?:한|된)다는|다는)?\s*"
    rf"(?:(?:앞|제|초기|이전|기존)\s*)*{_KO_NOTE}(?:은|는|을|를|이|가)?\s*"
    rf"(?:이제\s*|여기서\s*)?(?:{_KO_WITHDRAWAL})\s*[.。]?$",
))
_RETIREMENT_KO = re.compile(_KO_WITHDRAWAL)
_RETIREMENT_EN = re.compile(
    rf"{_EN_WITHDRAWAL}|\bretract|withdr(?:aw|ew)|not\s+(?:the|a)\s+(?:root\s+)?cause", re.I,
)
_CONDITIONAL = re.compile(
    r"\b(?:if|unless|would|should|might|could be|maybe|hypothetical|example|proposed|pending|tentative|"
    r"not (?:yet )?(?:ruled out|rejected|withdrawn|retracted))\b|"
    r"가정|예시|조건부|미확정|가능성|검토\s*중|예정|(?:라|이|된다|라면|했다|한다)면|[?？]",
    re.I,
)
_RESCINDED = re.compile(
    r"\b(?:retraction|withdrawal|correction)\s+(?:was |is )?(?:withdrawn|retracted|reverted|cancelled|canceled)\b|"
    r"(?:철회|정정|취소)(?:는|를|을|가)?\s*(?:되돌렸|취소했|취소합니다|번복했)|"
    r"\b(?:wording|spelling|typo)\s+(?:only|was corrected)\b|(?:표현|문구|오탈자)만|(?:결론|판단)은\s*그대로",
    re.I,
)
_LIMITED_CONCLUSION = re.compile(
    r"\b(?:this|the)\s+(?:result|correction|retraction|conclusion)\s+(?:only applies|applies only|is provisional)\b|"
    r"(?:이|해당|이번)\s*(?:결과|정정|판단|결론)(?:은|는|이|가)?[^\n.?!;]{0,30}"
    r"(?:에서만\s*(?:적용|유효|해당)|잠정적|미확정)", re.I,
)
_OTHER_ASSERTION = re.compile(
    rf"\b(?:{_EN_NOTE}|(?:root|main|confirmed) cause)\s+(?:is|was|were)\b|"
    r"(?:가설|진단|근본\s*원인|확인된\s*원인)(?:은|는|이었다|이었습니다)"
    r"|(?:원인|가설)(?:으로|로)\s*(?:확인했|확정했)",
    re.I,
)
_PRIOR = re.compile(
    rf"\b(?:{_EN_NOTE}|suspect(?:ed)?|believ(?:e|ed)|assum(?:e|ed)|tentative|as a cause|caused|"
    r"plan is|under the assumption)\b|"
    r"가설|진단|의심|초기\s*원인|보고\s*있|생각했|전제로|쓰면\s*됩니다|일치했습니다|판단했",
    re.I,
)
_HISTORY = re.compile(
    r"\b(?:history|timeline|original diagnosis|first hypothesis|initial (?:diagnosis|theory)|"
    r"at the time|before (?:we|the) (?:correction|revision|change|test))\b|"
    r"당시|초기\s*(?:진단|가설|기록)|처음\s*(?:판단|추정|뭐)|변경\s*이력|정정\s*전|과거",
    re.I,
)
_PRESENT = re.compile(r"\b(?:now|current|final|latest|confirmed)\b|지금|현재|최신|최종|확정", re.I)
_POSITION = re.compile(
    r"\b(?:(?:device|unit|rack|lane|slot|gate|sensor|pump|terminal)\s+[a-z]?\d+|"
    r"(?:device|unit|rack|lane|slot|gate|sensor|pump|terminal)\s+[a-z]\b|"
    r"primary|secondary|backup|spare|north|south|east|west|left|right)\b|"
    r"\d+\s*(?:호기?|층|채널|번(?!째|역|시도))|왼쪽|오른쪽|좌측|우측|예비",
    re.I,
)
_ENVIRONMENT = re.compile(
    r"\b(?:production|prod|staging|sandbox|simulation|test environment|mock)\b|운영\s*환경|스테이징|시험\s*환경|모의\s*환경",
    re.I,
)
_TERMINAL_DEVICE = re.compile(
    r"\b(?:on|for|at)\s+(?:the\s+)?"
    r"((?:device|unit|rack|lane|slot|gate|sensor|pump|terminal|controller)\s+[a-z0-9][a-z0-9_-]*)"
    r"\s*(?=[.,?!]|$)", re.I,
)
_WORD = re.compile(r"[a-z0-9]+(?:[._=-][a-z0-9]+)*|[가-힣]+", re.I)
_PARTICLE = re.compile(r"(?<=[가-힣])(?:에서는|에서도|에서|으로|부터|까지|에게|[은는이가을를의에로])$")
_ORDINALS = {word: number for number, word in enumerate("첫 두 세 네 다섯 여섯 일곱 여덟 아홉 열".split(), 1)}
_WRITTEN_ORDINAL = re.compile(r"(?<![가-힣])(" + "|".join(_ORDINALS) + r")\s*번째")
_CLAIM_TOKEN = re.compile(r"\d+번째|" + _WORD.pattern, re.I)
_IGNORE = frozenset("""
    a an the to of is was were as for from and on at i we my our it that this please again
    diagnosis hypothesis theory assumption explanation note recommendation previous earlier initial original
    cause wrong incorrect current final report thing something test check
    앞서 기존 이전 당초 처음 제가 초기 가설 진단 추정 판단 설명 메모 안내 권고 원인 결과 이번 오늘
    대해 해서 이번 확인 확인해 확인하겠습니다 다시 내용 지금 실제 실제로 무엇 어떻게
""".split())


@dataclass(frozen=True)
class _Withdrawal:
    row: Observation
    claim: tuple[str, ...]
    clause: str


def _words(text: str) -> tuple[str, ...]:
    text = _WRITTEN_ORDINAL.sub(lambda match: f"{_ORDINALS[match[1]]}번째", text)
    # Keep ordinal coordinates as a unit, rather than turning every number
    # before '번째' into an indistinguishable page or step.
    tokens = _CLAIM_TOKEN.findall(text.casefold())
    return tuple(
        word for token in tokens
        if len(word := _PARTICLE.sub("", token)) >= 2 and word not in _IGNORE
    )


def _retirement_cue(text: str) -> bool:
    return bool(_RETIREMENT_KO.search(text) or _RETIREMENT_EN.search(text))


def may_retract_diagnosis(row: Observation) -> bool:
    return bool(row.answer and row.stamp is not None and _retirement_cue(row.original or row.body))


def _withdrawals(row: Observation):
    text = row.original or row.body
    if not may_retract_diagnosis(row) or _RESCINDED.search(text) or _LIMITED_CONCLUSION.search(text):
        return
    for clause in _CLAUSES.split(text):
        clause = clause.strip()
        if len(clause) > 320 or _CONDITIONAL.search(clause):
            continue
        for pattern in _RETIREMENTS:
            if match := pattern.search(clause):
                claim = _words(match["claim"])
                if len(claim) >= 2 or (claim and re.search(r"[._=\d-]", claim[0])):
                    yield _Withdrawal(row, claim, clause)
                break


def _scope(text: str) -> tuple[frozenset[str], frozenset[str]]:
    positions = frozenset(
        re.sub(r"\s+", "", part.casefold()) for part in (*_POSITION.findall(text), *_TERMINAL_DEVICE.findall(text))
    )
    environment = frozenset(part.casefold() for part in _ENVIRONMENT.findall(text)) | qualifiers(text)
    return positions, environment


def _same_scope(old: Observation, new: _Withdrawal) -> bool:
    prior = old.request + " " + old.body
    discussed = new.row.request + " " + new.clause
    earlier, later = _scope(prior), _scope(discussed)
    explicit = _scope(new.clause)
    old_names = {name.casefold() for name in subject_names(old.request.rstrip(".!?"))}
    new_names = {name.casefold() for name in subject_names(new.row.request.rstrip(".!?"))}
    return (
        shift(old.body, old.request) == shift(new.clause, new.row.request)
        and (not old.setting_target or not new.row.setting_target or old.setting_target == new.row.setting_target)
        and not (old_names - new_names and new_names - old_names)
        and all(not (a and b and a != b) and not (bound - a) for a, b, bound in zip(earlier, later, explicit))
    )


def _prior_claim(row: Observation, revision: _Withdrawal) -> bool:
    claim = revision.claim
    terms = set(claim)
    body = _words(row.body)
    context = set(_words(row.request))
    present = set(body)
    exact = any(body[i:i + len(claim)] == claim for i in range(len(body) - len(claim) + 1))
    # A named memo can refer to a fuller version of the claim. Require
    # the same substantive terms in the earlier answer and its own request.
    restated = len(terms & present) >= 3 and terms <= (present | context)
    if not (exact or restated) or not _PRIOR.search(row.original or row.body):
        return False
    if _retirement_cue(row.body) and any(_withdrawals(row)):
        return False
    # Removing a mixed passage would also remove its independent diagnosis.
    if any(_OTHER_ASSERTION.search(part) and not (terms & set(_words(part))) for part in _CLAUSES.split(row.body)):
        return False
    earlier = present | context
    later = set(_words(revision.row.request + " " + revision.row.body))
    shared = (earlier & later) - terms
    explicit_pointer = len(claim) == 1 and re.search(r"[._=\d-]", claim[0])
    return len(shared) >= (1 if explicit_pointer or restated else 2)


def retracted_diagnoses(
    rows: list[Observation], query: str, related: Callable[[Observation, Observation], bool],
) -> set[int]:
    """Use the earlier answer and its own request to establish what was rejected."""
    if _HISTORY.search(query) and not _PRESENT.search(query):
        return set()
    excluded: set[int] = set()
    for row in rows:
        for revision in _withdrawals(row):
            for old in rows:
                if not old.answer or old.stamp is None or old.stamp >= row.stamp:
                    continue
                if old.source == row.source and old.order and row.order and old.order >= row.order:
                    continue
                if _prior_claim(old, revision) and _same_scope(old, revision) and related(old, row):
                    excluded.add(old.index)
    prompts = {(row.source, row.order - 1, row.request) for row in rows if row.index in excluded and row.order > 1}
    excluded.update(row.index for row in rows if not row.answer and row.body == row.request
                    and (row.source, row.order, row.request) in prompts)
    return excluded
