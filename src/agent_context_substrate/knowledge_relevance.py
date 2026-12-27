"""Query-dependent relevance for knowledge retrieval after candidate generation."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, replace
from functools import cached_property
from itertools import zip_longest
from pathlib import Path
import re

from .evidence_scope import (
    EvidenceScope, lettered_locations, matches_measurement_label, measurement_label, qualifiers, target_query,
)
from .measurement_revisions import MeasurementTopic, excluded_measurements
from .project_questions import ProjectQuestion, structured_answer
from .question_signals import (
    QuestionSignals, conflicting_validation, subject_names, translated_support, validation_answer, validation_topics,
)
from .retrieval_scoring import asks_continuity, make_snippet, opposing_periods, source_rank, temporal_preference
from .retrieval_types import RetrievalHit
from .setting_revisions import failed_assignment, parse_setting_assignment
from .step_revisions import resolved_checks, status_question
from .task_evidence import (
    Observation, TaskEvidence, different_subjects, retracted_decisions, shift, superseded_settings, supported_terms,
)
from .value_revisions import may_replace_value, superseded_values
from .workspace_evidence import (
    RevisionGroups, WorkspaceFilter, WorkspaceHints, bilingual_name, heading_name, names_other_product,
    short_project_name, short_workspace_hints, switched_product, title_workspace_hints, workspace_labels,
)


_TERM = re.compile(r"[^\W_]+(?:[._-][^\W_]+)*")
_SETTING_HISTORY = re.compile(
    r"\b(?:both|all|every)\b.{0,80}\b(?:values?|attempts?|recordings?|versions?)\b|"
    r"\b(?:why|reverted|rolled back|(?:change|update|assignment) failed)\b|"
    r"둘\s*다|두\s*(?:값|설정)|(?:설정|변경)\s*(?:값|기록|내역)(?:을|은)?\s*(?:모두|전부)|"
    r"(?:변경|설정|적용)\s*(?:이|에)?\s*실패|원복한|롤백한|이유", re.I,
)
_COUNT_MODIFIER = re.compile(
    r"(?:건|행|줄)(?:이.*|인가.*|이나|을|만|으로)?|남(?:았|겼).*|[가-힣]*었어|"
    r"어제|지난(?:주|달|해)|완료한|끝난|실측|관측|확정|측정한|기록한|수치|집계한|운영|파일|"
    r"건수|갯수|개수|최종적|누적|총계|합계|나온|보고된|발생한|등록된|확인된|달에|최종값|"
    r"rows?|lines?|records?|cases?|many|total|confirmed|observed|recorded|during|last|week|month|yesterday"
)
_COUNT_ONLY = re.compile(
    r"^(?:(?:최종|실측|실제|측정|확인|관측|집계|합계|누적|총계|결과|수치|전체|총|모두|건수|기록)"
    r"(?:은|는|이|가|한|된|해서|하면|해보니|값은)?\s*)*$"
)
_COUNT_END = re.compile(
    r"(?:입니다|이었습니다|이었어요|이었어|이다|으로\s*(?:확인|기록|집계|측정)(?:됐습니다|했습니다|됨|됩니다)|"
    r"이?\s*(?:확인|기록|집계|측정)(?:됐습니다|되었습니다|됨|됩니다))?[.。!]?"
)
_SCRIPT_BOUNDARY = re.compile(r"(?<=[가-힣])(?=[A-Za-z])|(?<=[A-Za-z0-9])(?=[가-힣])")
_NONQUERY = frozenset("""
    a an and are as at be been being by can could did do does for from had has have how i in is it
    its me more of on or our please should that the their then there these they this those to up us
    was we were what when where which who why will with would you your
    가장 그냥 대해 대해서 다시 무엇 무엇을 어떤 어떻게 언제 어디 어디까지 여기 함께 해줘 할 해야 하지
    기록에서 알려줘 알려주세요 보여줘 보여주세요 찾아줘 찾아주세요 정리해줘 정리해주세요
    에서 에서는 으로 으로는 랑 이랑 에는 하는 대한 그리고 말고
""".split())
_PARTICLE = re.compile(
    r"(?:에서의|에서는|에서도|에서|으로는|으로|까지|에게|한테|에는|에도|와의|하(?:고|면서|기로|는지|는|려면|는데)|"
    r"해야|부터|처럼|이나|이?랑|[은는이가을를의와과에로도만])$"
)
_GENERIC_LINK = frozenset("""
    file name method function class path type source handle code point entry here check reason needed
    latest current first initial original now still time result remaining before after work status issue
    함수 메서드 파일 이름 코드 경로 이유 원인 최신 초기 현재 처음 지금 관련 어떤 확인 결과 필요 남은
""".split())


def _mentions(context: str, term: str) -> bool:
    """An identifier component can begin a word, e.g. lease_ms, but not release."""
    if not term.isascii():
        return term in context
    pos = context.find(term)
    while pos > 0 and context[pos - 1].isascii() and context[pos - 1].isalnum():
        pos = context.find(term, pos + 1)
    return pos >= 0


_IDENTIFIER = re.compile(r"(?:[A-Za-z0-9]+[_.][\w.-]+|[A-Za-z]+[a-z][A-Z]\w*|[A-Z]+\d+)")
_ERROR = re.compile(r"\b(?:error|exception|failure|fails?|failed)\b|오류|에러|예외|실패", re.I)
_CODE_REQUEST = re.compile(
    r"\b(?:what|which)\b.{0,45}\berror code\b|(?:오류|에러)\s*코드.{0,24}(?:뭐|무엇|알려)|"
    r"(?:어떤|무슨)\s*(?:오류|에러)\s*코드", re.I,
)
_CODE_VALUE = re.compile(
    r"(?<![A-Za-z0-9_/\\])(?:0[xX][a-fA-F0-9]+|E[A-Z]{4,}|ERR?_[A-Z0-9_]+|E[-_]?\d{2,})"
    r"(?![A-Za-z0-9_/\\])|(?i:(?:error|code|HTTP|오류|에러|코드)(?:는|가|:)?\s*(?:was|is)?[ :#=\x60-]{0,6})"
    r"(?:\d{2,6}|[A-Z]{1,8}[-_]?\d{2,}|[A-Z]{2,}(?:_[A-Z0-9]+)+)(?![A-Za-z0-9_/\\])"
)
_INTENT_MARKERS = (
    (
        re.compile(r"\b(?:why|rationale|reason)\b|왜|이유|근거", re.I),
        re.compile(r"\b(?:because|rationale|due to|so that|in order to)\b|때문|하기 위해|이유|근거", re.I),
    ),
    (
        re.compile(r"\b(?:resume|pick up|checkpoint|next steps?|what remains)\b|이어[서갈]|다시 시작|어디까지\s*(?:했|진행|끝|완료)|다음 작업", re.I),
        re.compile(r"\b(?:next (?:steps?|checkpoint|actions?)|remaining|pending|still needs?)\b|다음 (?:작업|단계|검증)|남은|미완료", re.I),
    ),
    (
        re.compile(r"\b(?:permitted|allowed|allowlist)\b|허용|허가|권한|수집\s*범위", re.I),
        re.compile(r"\b(?:permitted|allowed|allowlist|restricted|only)\b|허용|허가|제한|권한|범위|만\s*(?:수집|저장)", re.I),
    ),
    (
        re.compile(r"\b(?:block|prevent|forbid)\b|차단|막(?:아|는|을|히)|금지", re.I),
        re.compile(r"\b(?:block(?:ed)?|prevent(?:ed)?|forbidden|unless)\b|차단|금지|불가|막(?:아|는|을|히)|중단|경우에만", re.I),
    ),
    (
        re.compile(r"\b(?:after the correction|corrected|superseded|final value)\b|최종 값|정정|수정된 값", re.I),
        re.compile(r"\b(?:corrected|correction|supersedes|final value)\b|정정|수정된 값|최종 값|대체", re.I),
    ),
)
_DATE_NOUN = re.compile(r"\bdate\b|날짜|일자", re.I)
_DATE_FIELD = re.compile(r"날짜|일자|(?:점검|출시|배포|재개|예약|개통|납품|공개|개장|시작|종료|확정|마감)일")
_DATE_QUESTION = re.compile(
    r"\b(?:when|what|which|give|find|tell)\b|언제|며칠|(?:날짜|일자)(?:가|는|를)?\s*(?:알려줘|알려주세요)?\s*$", re.I
)
_DATE_METADATA = re.compile(
    r"\bdate[ -](?:format\w*|pars\w*|field|column|type|validat\w*)\b|(?:날짜|일자)\s*(?:형식|포맷|파싱|필드|열|검증)",
    re.I,
)
_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
    r"Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE_VALUE = re.compile(
    r"(?<![A-Za-z0-9_])\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?![A-Za-z0-9_])|(?:\d{4}년\s*)?\d{1,2}월\s*\d{1,2}일|"
    rf"\b{_MONTH}\.?\s+\d{{1,2}}\b|\b\d{{1,2}}\s+{_MONTH}\b",
    re.I,
)
_EVENT = re.compile(r"\b(?:launch\w*|deploy\w*|releas\w*|rollout|go[- ]live)\b|배포|출시|오픈|공개", re.I)
_APPROVAL = re.compile(r"\b(?:approv\w+|confirm\w+|final)\b|승인|확정", re.I)
_APPROVAL_DATE = re.compile(
    r"\bapproval date\b|\b(?:what|which) date (?:was|did)\b.{0,75}\bapprov\w+\b|승인\s*(?:날짜|일자|일)", re.I,
)
_APPROVED_ON = re.compile(r"\b(?:approved|confirmed|signed off)\s+on\s*$", re.I)
_EVENT_ON = re.compile(r"\bfor\s+(?:(?:the\s+)?(?:launch|deployment|rollout|release)(?:\s+on)?\s+)?$", re.I)
_PRODUCTION = re.compile(r"\bprod(?:uction)?\b|운영|프로덕션", re.I)
_TENTATIVE = re.compile(
    r"\b(?:not|no|pending|tentative|proposed|trial|draft|unconfirmed|unapproved|awaiting)\b|"
    r"미정|미승인|미확정|예정안|아니|없|승인\s*대기",
    re.I,
)
_CLAUSE = re.compile(r"[;!?\n]+|\.(?=\s|$)| (?=(?:Request|Then|Outcome): )")
_BULLET = re.compile(r"^(\s*[-*+•]\s+)")
_MODIFIER = re.compile(
    r"기존|모든|최신|예전|전체|이전|현재|같은|새로운|해당|관련|확인|검사|조건|"
    r"previous|existing|old|current|same|after|before|still|under|check\w*|condition\w*", re.I,
)
_OTHER_EVENT = re.compile(r"\b(?:rollback|rolled back|revert\w*|cancellation|cancelled|canceled)\b|롤백|취소|철회", re.I)
_NEUTRAL_LABELS = frozenset("""
    Approved Approval Confirmed Deployment Deploy Production Release Launch Date Scheduled Rollout
    Status Code Returned Error Failed Received Result Final Test Testing Runtime Revised Confirm
""".split())
_PERSISTENCE = re.compile(
    r"보존|유지|호환|재사용|그대로|유효|무효|더 이상|깨졌|손실|유실|"
    r"\b(?:preserv\w*|retain\w*|still|surviv\w*|unchanged|invalidated|broken|no longer|lost|compatible)\b", re.I,
)
_REFERENCE_QUERY = re.compile(
    r"(?:근거|참조|증거|인용|원문|출처).{0,10}(?:위치|포인터|경로|링크|열|찾)|"
    r"\b(?:citations?|references?|permalinks?|source links?|bookmarks?|pointers?)\b", re.I,
)
_REFERENCE = re.compile(
    r"(?:근거|참조|증거|인용|원문|출처).{0,10}(?:위치|포인터|참조|경로|링크|열|찾|주소|연결)|"
    r"\b(?:citations?|references?|permalinks?|source links?|bookmarks?|pointers?|links?|anchors?)\b", re.I,
)
_CLOCK = re.compile(r"시각|타임스탬프|시간|일시|\b(?:time|timestamp|clock|mtime)\b", re.I)
_ORDER = re.compile(r"정렬|순서|우선|최신|최근|\b(?:order|sort|rank|newest|recent|recency|latest)\w*\b", re.I)
_CLOCK_SOURCE = re.compile(
    r"(?:원본|기록|수정|작성|생성|저장|발생|수집|게시|메시지|파일|수신).{0,16}(?:시각|타임스탬프|일시|시간)|"
    r"\b(?:mtime|timestamp|(?:creation|event|source|message|file|modification|modified|arrival) time)\b", re.I,
)
_SCOPE_REQUEST = re.compile(
    r"허용\s*(?:범위|대상|목록|폴더|경로)|수집\s*(?:허용\s*)?범위|"
    r"\b(?:allowlist|allowed (?:paths|folders|locations)|permitted (?:scope|sources))\b", re.I,
)
_SCOPE_RULE = re.compile(
    r"허용|(?:에서|만)\s*수집|(?:대상|범위).{2,20}(?:로|만)\s*제한|"
    r"\b(?:allowlist|permitted|allowed|restricted to|only (?:collect|store))\b", re.I,
)
_PRIVACY = re.compile(r"민감|개인정보|비밀|마스킹|\b(?:sensitive|privacy|secrets?|redact\w*|pii)\b", re.I)
_PROTECTION = re.compile(r"마스킹|가려|가림|숨김|비식별|노출|\b(?:redact\w*|masked|hidden|exposed)\b", re.I)
_PREREQUISITE = re.compile(
    r"무엇이?\s*(?:있어야|필요)|충족해야|필요한\s*조건|\bwhat (?:is required|must|conditions)\b", re.I,
)
_REQUIREMENT = re.compile(
    r"충족|필수|일치|필요|경우에만|때만|\b(?:must|required|matches?|only if|requires?)\b", re.I,
)
_GROUPING = re.compile(r"(?:어떤|무슨|어느)\s*단위|단위로\s*나[눠누]|묶는\s*기준|\b(?:granularity|grouped by)\b", re.I)
_GROUP_VALUE = re.compile(
    r"[가-힣]{2,}별로|[가-힣]{2,}\s*(?:단위로|마다)|"
    r"\b(?:per[ -]\w+|grouped by|for each|one (?:record|entry) per)\b", re.I,
)
_STATUS_CELL = re.compile(
    r"\|\s*(?:enabled|disabled|on|off|yes|no|pending|활성(?:화)?|비활성(?:화)?|켬|끔|허용|제외|보류|차단)\s*\|", re.I,
)
_PART_FIELDS = tuple(re.compile(pattern, re.I) for pattern in (
    r"\bmodel (?:number|code|id)\b|모델\s*(?:명|번호)|형번",
    r"\bserial (?:number|code|id)\b|일련\s*번호|시리얼\s*번호",
    r"\bpart (?:number|code|id)\b|부품\s*번호|품번",
))
_PART_ID = re.compile(
    r"(?<![a-z0-9])(?:[a-z]+[./_-]?)?\d{2,}(?:[a-z./_-][a-z0-9_-]*)?(?![a-z0-9])", re.I,
)
_UNDECIDED = re.compile(
    r"미정|미확정|결정되지|정하지\s*않|선정하지\s*않|아직.{0,20}없|"
    r"\b(?:undecided|unknown|tbd|not (?:yet )?(?:chosen|selected|determined|decided|specified|known))\b", re.I,
)
_SECOND_QUESTION = re.compile(
    r"(?:어떻게|무엇|뭐|어디|무슨|어떤|어느|왜)|\b(?:what|which|where|how|why)\b", re.I,
)
_ASK = re.compile(r"어떻게|무엇|뭐|어디|무슨|어떤|어느|왜|언제|\b(?:what|which|where|how|why|when)\b", re.I)
_ASK_JOIN = re.compile(r"(?<=[고며]),\s+|,\s+and\s+|(?<=[?？])\s+(?:그리고\s+|and\s+)?", re.I)
_OBJECT_JOIN = re.compile(
    r"(?:(?<=ID)|(?<=경로)|(?<=시각)|(?<=번호)|(?<=이름)|(?<=명령)|(?<=명령어))(?:이?랑|하고|[와과]),?\s+|"
    r",\s*그리고\s+별도로\s+", re.I,
)
_OTHER_OBJECT = re.compile(
    r"(?:테스트|검사)\s*(?:이름|명|에서)|(?:작업|실행|빌드)\s*(?:번호|ID)|"
    r"(?:워크북|통합\s*문서|스프레드시트)\s*(?:탭|시트)|쿼리\s*(?:문자열|파라미터|매개변수)", re.I,
)
_CONDITION = re.compile(r"면(?:서)?\s|경우|\b(?:if|when|unless)\b", re.I)
_DURATION_LIMIT = re.compile(r"때까지|기 전까지|\buntil\b", re.I)
_TEST_QUERY = re.compile(r"테스트|시험|검수|인수|리허설|\b(?:test|trial|rehearsal|acceptance)\b", re.I)
_ASKS_FOR_RECORD = re.compile(
    r"(?:뭘|무엇|어디|어떤|어느|증빙|파일|로그).{0,36}(?:남기|남겨|기록|저장|제출)|"
    r"\b(?:what|where|which)\b.{0,48}\b(?:record|save|log|keep|submit)\b", re.I,
)
_RECORD_FILE = re.compile(
    r"\x60(?:[a-z][a-z0-9_-]*/){0,3}[a-z][a-z0-9_.-]*\.(?:csv|tsv|jsonl?|log|txt|md)\x60", re.I,
)
_ACCEPTANCE_RECORD = re.compile(
    r"FILE에 [가-힣a-zA-Z ]{1,50}(?:남기|기록하|저장하)는 (?:것이|게) (?:인수|검수|통과|합격) (?:조건|기준)(?:입니다|이다|이에요)|"
    r"(?:record|save|log) [a-z ]{1,50} (?:in|to) FILE as (?:the )?acceptance evidence|"
    r"(?:For acceptance|To pass), (?:record|save|log) [a-z ]{1,50} (?:in|to) FILE", re.I,
)
_OTHER_RECORD = re.compile(
    r"다른|대신|이전|기존|교체|정정|아니|않|제외|취소|보류|실패한|과거|별도|예시|가정|변경|"
    r"\b(?:not|another|other|instead|previous|old|example|separate|except|only if)\b", re.I,
)
_ENGLISH_REQUEST = re.compile(r"영문|영어|영한\s*번역|한영\s*번역|\bin english\b", re.I)
_ENGLISH_SENTENCE = re.compile(r"\b[A-Za-z]{2,}(?:[ -]+[A-Za-z]{2,}){3}\b")


def _supplement(text: str, scope: EvidenceScope) -> frozenset[str]:
    """Identify a separately asked non-quantity question, never a unit conversion."""
    if not scope.unit or scope.alternatives:
        return frozenset()
    boundary = re.search(r"(?:[?？!]|\.(?=\s))\s*", text)
    if not boundary:
        return frozenset()
    first, tail = text[:boundary.start()], text[boundary.end():]
    if (not _SECOND_QUESTION.search(tail) or not EvidenceScope.parse(first).unit
            or EvidenceScope.parse(tail).quantitative or subject_names(tail)):
        return frozenset()
    return frozenset(
        _word(t) for t in _tokens(tail) if len(t) >= 2 and t.casefold() not in _NONQUERY
        and not _SECOND_QUESTION.fullmatch(t)
    )


def _assertions(text: str):
    for part in re.split(r"[;\n]+|(?<=[!?？])|\.(?=\s|$)", text):
        part = part.strip()
        if part and not part.endswith(("?", "？")) and not part.startswith(("Request:", "Then:")):
            yield part


@dataclass(frozen=True)
class _AnswerCue:
    predicate: re.Pattern[str]
    subject: re.Pattern[str] | None = None


def _answer_cue(query: str) -> _AnswerCue | None:
    if asks_continuity(query) or (_REFERENCE_QUERY.search(query) and re.search(
        r"(?:갱신|이전|변경|복원|바꾼|새\s*형식|재색인|reindex|after|updated)", query, re.I,
    )):
        return _AnswerCue(_PERSISTENCE, _REFERENCE if _REFERENCE_QUERY.search(query) else None)
    if _ORDER.search(query) and _CLOCK.search(query):
        return _AnswerCue(_CLOCK_SOURCE)
    if _SCOPE_REQUEST.search(query):
        return _AnswerCue(_SCOPE_RULE)
    if _PRIVACY.search(query):
        return _AnswerCue(_PROTECTION)
    if _PREREQUISITE.search(query):
        return _AnswerCue(_REQUIREMENT)
    if _GROUPING.search(query):
        return _AnswerCue(_GROUP_VALUE)
    return None


_EXAMPLE_DATA = re.compile(
    r"\b(?:sandbox|mock|fake|dummy|synthetic|fixture|trial|demo)\b|\btest (?:data|values?|environment)\b"
    r"|샌드박스|모의\s*(?:데이터|환경)|가짜|시험용|테스트용|(?:시험|테스트)\s*(?:환경|데이터|값)", re.I,
)
_EXAMPLE_REQUEST = re.compile(
    r"\b(?:example|unapproved|rejected|simulation|test workspace|test case)\b|예시|실험|미승인|반려|테스트\s*케이스", re.I,
)
_NOT_APPLICABLE = re.compile(
    r"\b(?:unrelated|unapproved|non-production|for (?:tests?|demonstration) only)\b"
    r"|\bnot (?:an? |the |for )?(?:approved|production|applicable|real)\b"
    r"|무관|미승인|운영.{0,12}(?:아님|아니|금지|미적용)|(?:적용|사용)하지 않", re.I,
)


def _applicable_hit(hit: RetrievalHit, terms: list[str]) -> RetrievalHit | None:
    """Filter explicitly disclaimed examples before scoring or rendering snippets."""
    text = hit.search_text or hit.snippet
    if not _NOT_APPLICABLE.search(text) or not _EXAMPLE_DATA.search(text):
        return hit
    kept = []
    # A disclaimer may wrap onto the following line. Keep independent
    # statements and do not propagate it into a separate paragraph.
    for paragraph in re.split(r"\r?\n[ \t]*\r?\n", text):
        if _EXAMPLE_DATA.search(paragraph) and _NOT_APPLICABLE.search(paragraph):
            clauses = [part.strip() for part in _dated_clauses(paragraph) if part.strip()]
            marked = [
                i for i, part in enumerate(clauses) if _NOT_APPLICABLE.search(part) or _EXAMPLE_DATA.search(part)
            ]
            # Do not strip both warnings and leave an intervening trial value
            # looking like an independent, verified fact.
            if marked:
                kept.extend(clauses[:marked[0]])
                kept.extend(clauses[marked[-1] + 1:])
        else:
            kept.append(paragraph)
    if not any(line.strip() and not line.lstrip().startswith("#") for block in kept for line in block.splitlines()):
        return None
    filtered = "\n".join(kept).strip()
    # A generated title can be the first 80 characters of the rejected example.
    title = hit.title
    if hit.source_type == "atom" or _EXAMPLE_DATA.search(title) or _NOT_APPLICABLE.search(title):
        title = filtered[:80]
    return replace(hit, title=title, search_text=filtered, snippet=make_snippet(filtered, terms))


def _word(token: str) -> str:
    token = token.casefold()
    if re.search("[가-힣]", token):
        stem = _PARTICLE.sub("", token)
        return stem if len(stem) >= 2 else token
    if token.isascii() and token.isalpha():
        if len(token) >= 6 and token.endswith("ies"):
            return token[:-3] + "y"
        if len(token) >= 5 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
            return token[:-1]
    return token


def _tokens(text: str) -> list[str]:
    return _TERM.findall(_SCRIPT_BOUNDARY.sub(" ", text))


def _words(tokens: list[str]) -> set[str]:
    return {word for token in tokens for word in (token.casefold(), _word(token))}


def _matched_terms(terms: tuple[str, ...], words: set[str]) -> frozenset[str]:
    """The first word at or after a prefix is enough to test that prefix."""
    matched = words.intersection(terms)
    ordered = None
    for term in terms:
        if term in matched or len(term) < (4 if term.isascii() else 2):
            continue
        if ordered is None:
            ordered = sorted(words)
        slot = bisect_left(ordered, term)
        if slot < len(ordered) and ordered[slot].startswith(term):
            matched.add(term)
    return frozenset(matched)


def _dated_clauses(text: str):
    # Protect abbreviated months from the sentence splitter. The dates still
    # have their original spelling in the snippet we return.
    start = 0
    dates = iter(_DATE_VALUE.finditer(text))
    date = next(dates, None)
    for boundary in _CLAUSE.finditer(text):
        while date and date.end() <= boundary.start():
            date = next(dates, None)
        if date and date.start() < boundary.start() < date.end():
            continue
        yield text[start:boundary.start()]
        start = boundary.end()
    yield text[start:]


@dataclass(frozen=True)
class _Match:
    hit: RetrievalHit
    score: float
    snippet: str
    evidence: str
    matched: frozenset[str]


@dataclass(frozen=True)
class KnowledgeQuery:
    terms: list[str]
    words: tuple[str, ...]
    identifiers: frozenset[str]
    markers: tuple[re.Pattern[str], ...]
    requires_identifier: bool
    asks_for_date: bool
    asks_for_event_date: bool
    asks_for_approved_date: bool
    asks_for_production_date: bool
    asks_for_code: bool
    date_subject: tuple[str, ...]
    requests_examples: bool
    temporal: int
    scope: EvidenceScope
    cue: _AnswerCue | None
    signals: QuestionSignals
    supplemental_words: frozenset[str]
    part_field: re.Pattern[str] | None
    text: str
    localized: tuple[str, str] | None = None
    abbreviated: tuple[str, str] | None = None

    @cached_property
    def short_name(self) -> str:
        if self.scope.historical or self.scope.comparing or len(self.words) < 3 or self.localized_project:
            return ""
        return short_project_name(self.text, self.signals.subject)

    @property
    def inferred_workspace(self) -> bool:
        return bool(self.localized or self.abbreviated)

    @property
    def inferred_name(self) -> str:
        """An inferred name cannot displace direct evidence in a different folder."""
        if self.abbreviated:
            return self.abbreviated[0]
        if self.localized and self.signals.project and self.signals.project.structured:
            return self.localized[0]
        return ""

    @cached_property
    def locations(self) -> tuple[str, ...]:
        return lettered_locations(self.text)

    def infer_workspace(
        self, exports: dict[str, Path], retired: set[str], within: WorkspaceFilter | None,
        *, direct_session: str | None = None,
    ) -> tuple[KnowledgeQuery, WorkspaceHints | None]:
        if self.localized_project:
            hints = title_workspace_hints(
                self.bilingual_name, exports, retired, supports_title=self.localized_project.shared, within=within,
                check_answer_shape=self.localized_project.structured is not None,
            )
            if hints:
                return self.localized_question(), hints
        elif self.short_name:
            hints = short_workspace_hints(self.short_name, exports, retired, within=within, direct_session=direct_session)
            if hints:
                return replace(self, abbreviated=(self.short_name, hints.full_name)), hints
        return self, None

    @cached_property
    def bilingual_name(self) -> tuple[str, str] | None:
        if self.scope.quantitative or self.asks_for_date or self.asks_for_code or self.requires_identifier:
            return None
        if (not self.signals.subject and not self.scope.historical and not self.scope.comparing
                and len(self.words) >= 5 and structured_answer(self.text)):
            return heading_name(self.text) or bilingual_name(self.text, self.signals.subject)
        return bilingual_name(self.text, self.signals.subject)

    @cached_property
    def localized_project(self) -> ProjectQuestion | None:
        if not self.bilingual_name:
            return None
        alias, label = self.bilingual_name
        stripped = self.text.replace(label, " ").replace(alias, " ")
        project = ProjectQuestion.parse(stripped, label, localized=True)
        return project if len(project.topics) >= 2 else None

    @cached_property
    def workspaces(self) -> dict[str, str]:
        if (subject := self.signals.subject) and (match := subject.search(self.text)):
            return workspace_labels(match.group())
        return workspace_labels(self.text)

    @cached_property
    def metric(self) -> MeasurementTopic:
        return MeasurementTopic.parse(self.words)

    @cached_property
    def count_topics(self) -> frozenset[str]:
        """Exclude time, unit and recording language from subject attribution."""
        terms = self.task.terms or self.metric.names
        return frozenset(term for term in terms if not _COUNT_MODIFIER.fullmatch(term))

    @cached_property
    def counted_event(self) -> str:
        # In "창고 반품 실패가 실제 몇 건", the last specific noun names
        # the event. A nearby count of successful returns is not an answer.
        if not (m := re.search(r"몇\s*(?:건|행|줄)", self.text)):
            return ""
        before = self.text[:m.start()].casefold()
        return max((w for w in self.count_topics if w in before),
                   key=lambda w: (before.rfind(w) + len(w), len(w), w), default="")

    def _attributed_count(self, statement: str, request: str) -> bool:
        """The unit alone does not connect a count to the requested event."""
        if opposing_periods(self.text, statement):
            return False
        topics = self.count_topics
        if not topics:
            return True
        event = self.counted_event
        if event and not _mentions(statement.casefold(), event):
            value = self.scope.unit.search(statement)
            if (not value or not _mentions(request.casefold(), event)
                    or not _COUNT_ONLY.fullmatch(statement[:value.start()].strip())
                    or not _COUNT_END.fullmatch(statement[value.end():].strip())
                    or opposing_periods(self.text, request)):
                return False
        context = (statement + " " + request).casefold()
        return sum(_mentions(context, term) for term in topics) >= (2 if len(topics) >= 4 else 1)

    @cached_property
    def task(self) -> TaskEvidence:
        return TaskEvidence.parse(self.text, self.signals.subject)

    @cached_property
    def reading(self) -> tuple[str, ...]:
        if not self.scope.unit or self.scope.alternatives or self.scope.comparing:
            return ()
        return measurement_label(self.text)

    @cached_property
    def detailed_question(self) -> bool:
        """A lone shared word cannot support a detailed, unnamed question."""
        return bool(
            self.scope.single_question and not self.signals.subject and not self.scope.quantitative
            and not self.identifiers and not self.scope.historical and len(self.task.terms) >= 5
        )

    def supported_statement(self, part: str) -> bool:
        """One topic and a second query word in a single statement."""
        return any(term in part for term in self.task.terms) and self._coverage(part) >= 2

    def _terminal_followup(self, text: str, request: str) -> bool:
        """Match an abbreviated terminal name only for a grounded next action."""
        if (self.scope.quantitative or self.scope.requested != {"kiosk"} or not self.task.followup
                or not self.task.topic or self.task.topic[1] != "키오스크"):
            return False
        location = self.task.topic[0]
        # An object followed by a connective verb ends the earlier step.
        # A noun ending in 고 (such as 창고) is still a location.
        named = re.sub(r"[을를]\s+[가-힣]+고\s+(?=단말)", ", ", text)
        if any(term != location for term in re.findall(r"([\w-]{2,})\s+단말", named)):
            return False
        return bool(
            re.search(rf"(?<![가-힣]){re.escape(location)}\s+단말", request)
            and "단말" in text and not qualifiers(f"{text} {request}")
            and self.task.supports_topic(text, "")
        )

    @cached_property
    def validation_fields(self) -> tuple[re.Pattern[str], ...]:
        if self.scope.quantitative or self.scope.historical or self.identifiers or self.signals.subject:
            return ()
        return validation_topics(self.text)

    def indirect_support(self, text: str, request: str) -> int:
        """Short structured or translated answers can omit the request vocabulary."""
        if self.validation_fields and validation_answer(self.validation_fields, request, text):
            return 4
        if (
            self.detailed_question and _ENGLISH_REQUEST.search(request) and _ENGLISH_SENTENCE.search(text)
            and not re.search("[가-힣]", text) and self.supported_statement(request.casefold())
        ):
            # As with intent markers, a concept in the answer itself is
            # stronger than a lexically similar request from another turn.
            return 2 + 2 * translated_support(self.text, request, text)
        return 0

    @classmethod
    def parse(cls, query: str, *, include_history: bool = False) -> KnowledgeQuery:
        query = target_query(query)
        first_question = query.split("?", 1)[0]
        asks_for_date = bool(
            _DATE_NOUN.search(first_question) and _DATE_QUESTION.search(first_question)
            and not _DATE_METADATA.search(first_question)
        )
        text = first_question if asks_for_date else query
        parsed = [*_tokens(text), *lettered_locations(text)]
        tokens = list(dict.fromkeys(token.casefold() for token in parsed))
        words = tuple(dict.fromkeys(_word(token) for token in tokens if len(token) >= 2 and token not in _NONQUERY))
        terms = list(dict.fromkeys([*(t for t in tokens if len(t) >= 2 and t not in _NONQUERY), *words]))
        identifiers = frozenset(token.casefold() for token in parsed if _IDENTIFIER.fullmatch(token))
        asks_for_code = bool(_CODE_REQUEST.search(text) and not _CODE_VALUE.search(text))
        date_subject = tuple(
            word for word in words
            if not (word.startswith("언제") or _DATE_NOUN.search(word) or _EVENT.search(word)
                    or _APPROVAL.search(word) or _PRODUCTION.search(word))
        ) if asks_for_date else ()
        scope, preference = EvidenceScope.with_preference(text)
        return cls(
            terms,
            words,
            identifiers,
            tuple(candidate for request, candidate in _INTENT_MARKERS if request.search(text)),
            not asks_for_code and bool(identifiers) and (len(words) == len(identifiers) or bool(_ERROR.search(text))),
            asks_for_date,
            asks_for_date and bool(_EVENT.search(text)),
            asks_for_date and bool(_APPROVAL.search(text)),
            asks_for_date and bool(_PRODUCTION.search(text)),
            asks_for_code,
            date_subject,
            bool(_EXAMPLE_DATA.search(query) or _EXAMPLE_REQUEST.search(query)),
            preference if query == text else temporal_preference(query),
            replace(scope, current=False, historical=True) if include_history else scope,
            _answer_cue(query), QuestionSignals.parse(text),
            _supplement(text, scope), next((p for p in _PART_FIELDS if p.search(text)), None),
            text,
        )

    def in_workspace(self, labels: set[str]) -> KnowledgeQuery:
        """An exact workspace match can disambiguate a capitalized phrase."""
        if self.localized:
            return self
        matched = labels.intersection(self.workspaces.values())
        subject = self.signals.subject
        if len(matched) > 1 and subject:
            matched = {label for label in matched if subject.fullmatch(label)}
        if len(matched) != 1:
            return self
        label = next(iter(matched))
        if subject and not subject.fullmatch(label):
            return self
        # Everyone in this workspace already has the same anchor. Repeating
        # its name in the title cannot make one answer more relevant.
        name = _words(_tokens(label))
        words = tuple(word for word in self.words if word not in name)
        identifiers = self.identifiers - {t.casefold() for t in _tokens(label)}
        signals = (replace(self.signals, project=ProjectQuestion.parse(self.text, label))
                   if subject else QuestionSignals.parse(self.text, workspace=label))
        return replace(self, words=words or self.words, identifiers=identifiers,
                       requires_identifier=self.requires_identifier and bool(identifiers), signals=signals)

    def localized_question(self) -> KnowledgeQuery:
        """Remove both spellings of a verified label before matching the task."""
        if not self.bilingual_name:
            return self
        alias, label = self.bilingual_name
        stripped = self.text.replace(label, " ").replace(alias, " ")
        signals = QuestionSignals.parse(stripped, workspace=label)
        names = _words(_tokens(f"{label} {alias}"))
        return replace(
            self, localized=self.bilingual_name, signals=replace(signals, project=self.localized_project),
            words=tuple(w for w in self.words if w not in names),
        )

    def superseded(self, samples: list[Observation], groups: RevisionGroups | None = None) -> set[int]:
        if len(samples) < 2:
            return set()
        from .diagnosis_revisions import may_retract_diagnosis

        if not self.scope.quantitative and not self.asks_step_status and not any(
            row.answer and (self.task.may_change(row.body, current=self.scope.current)
                            or self.signals.revision(row.body) or row.assigned or row.rejected_setting
                            or may_replace_value(row) or may_retract_diagnosis(row)) for row in samples
        ):
            return set()
        excluded = self._compare(samples, groups)
        if self.temporal < 0 or self.scope.historical or self.scope.comparing:
            return excluded
        # Tied or missing clocks have no ordering across sources. Inside a
        # single transcript, an explicit correction still has an order.
        transcripts: dict[str, list[Observation]] = {}
        for row in samples:
            if row.order:
                transcripts.setdefault(row.source, []).append(row)
        for rows in transcripts.values():
            if len(rows) < 2:
                continue
            clocks = {row.stamp for row in rows}
            if None not in clocks and len(clocks) == len(rows):
                continue
            # Don't override contradictory, known source times.
            known = [r.stamp for r in sorted(rows, key=lambda r: r.order) if r.stamp is not None]
            if known != sorted(known):
                continue
            ordered = [replace(row, stamp=row.order) for row in rows]
            excluded.update(self._compare(ordered, None, explicit_only=True))
        return excluded

    @cached_property
    def asks_step_status(self) -> bool:
        return (self.temporal >= 0 and not self.scope.historical and not self.scope.quantitative
                and not self.asks_for_date and not self.asks_for_code and not self.requests_examples
                and status_question(self.text))

    def _compare(
        self, samples: list[Observation], groups: RevisionGroups | None, *, explicit_only: bool = False,
    ) -> set[int]:
        def same_workspace(old: Observation, new: Observation) -> bool:
            if old.source == new.source:
                return True
            if not groups or (key := groups.group(old.source)) is None:
                return False
            return key == groups.group(new.source)

        excluded = set()
        if not (self.scope.comparing or self.scope.alternatives):
            excluded = retracted_decisions(
                samples, self.text, self.task.terms, historical=self.temporal < 0 or self.scope.historical,
                related=same_workspace,
            )
            if self.temporal >= 0 and not self.scope.historical:
                from .diagnosis_revisions import retracted_diagnoses

                if self.asks_step_status:
                    excluded.update(resolved_checks(samples, self.text, same_workspace))
                if not explicit_only:
                    excluded.update(superseded_values(samples, self.text, related=same_workspace))
                    excluded.update(retracted_diagnoses(samples, self.text, same_workspace))
                excluded.update(superseded_settings(
                    samples, self.text, same_workspace, keep_prior=bool(_SETTING_HISTORY.search(self.text)),
                ))
        if self.scope.current and not (self.scope.historical or self.scope.comparing or self.scope.alternatives):
            excluded.update(self.task.revoked_rules(samples, related=same_workspace))
        if not self.scope.quantitative and not self.signals.subject:
            if self.temporal < 0 or self.scope.historical or self.scope.comparing:
                return excluded

            def related(old: Observation, new: Observation) -> bool:
                # Verify directories only for a pair that would otherwise
                # supersede. Most hits share a word but no actual property.
                if (shift(old.body, old.request) != shift(new.body, new.request)
                        or different_subjects(old.request, new.request) or different_subjects(old.body, new.body)):
                    return False
                return same_workspace(old, new)

            return excluded | self.task.superseded(samples, current=self.scope.current, measured=False,
                                                   related=related, explicit_only=explicit_only)
        by_group: dict[object, list[Observation]] = {}
        multiple = any(row.source != samples[0].source for row in samples)
        for row in samples:
            key = groups.group(row.source) if groups and multiple else row.source
            if key is None:
                # Older exports may not have a cwd. Preserve comparison of
                # explicitly named readings, but never infer a shared task
                # from an inherited title or an unknown source.
                if not (self.scope.quantitative and self.signals.subject and self.signals.subject.search(row.body)):
                    key = row.source
            # Several devices can report the same abbreviated value. When
            # asking for their common metric, resolve updates per device.
            device = ()
            if len(self.reading) == 2 and not self.signals.subject:
                for statement in (row.body, row.request):
                    label = measurement_label(statement)
                    if len(label) >= 3 and label[-2:] == self.reading:
                        device = label[:-2]
                        break
            by_group.setdefault((key, shift(row.body, row.request), device), []).append(row)
        return excluded | {index for rows in by_group.values() if len(rows) > 1
                           for index in self._superseded(rows, explicit_only=explicit_only)}

    def _superseded(self, samples: list[Observation], *, explicit_only: bool = False) -> set[int]:
        """Check revisions against the same rows before discarding anything.

        A general correction can retire the fully labelled original. Its
        measured value is still needed to identify later abbreviated copies.
        """
        excluded = set()
        if self.temporal >= 0 and not self.scope.historical:
            excluded = self.signals.superseded(self.words, (
                (row.index, row.body, row.request + " " + row.context, row.stamp) for row in samples if row.answer
            ))
        if self.scope.unit:
            excluded.update(excluded_measurements(self.scope, self.signals.subject, self.words, (
                (row.index, row.body, row.request, row.stamp, row.source) for row in samples if row.answer
            )))
        # An off-topic measurement cannot serve as a later revision of
        # the target. Keep the original set for abbreviated copies above.
        if self.temporal >= 0 and not self.scope.historical and not self.scope.comparing:
            excluded.update(self.task.superseded(
                (row for row in samples if row.index not in excluded),
                current=self.scope.current, measured=self.scope.quantitative, explicit_only=explicit_only,
            ))
        if not explicit_only and (self.temporal > 0 or self.scope.comparing):
            missing = frozenset(
                row.index for row in samples if self.scope.current and row.answer and row.index not in excluded
                and self.scope.unit and not self.scope.unit.search(row.body)
                and self.task.unavailable(row.body, "", row.request)
            )
            excluded.update(self.scope.older_samples(self.words, (
                (row.index, row.body, row.request, row.stamp)
                for row in samples if row.answer and row.index not in excluded and not row.requested_setting
            ), missing=missing))
        return excluded

    def answer_clause(self, text: str) -> str:
        """Reward the requested relation only beside the subject, never across sections."""
        cue = self.cue
        if not cue:
            return ""
        candidates = []
        for part in _CLAUSE.split(text):
            if not cue.predicate.search(part):
                continue
            lower = part.casefold()
            if cue.subject:
                if not cue.subject.search(part):
                    continue
            elif not any(term in lower and not cue.predicate.fullmatch(term) for term in self.words):
                continue
            candidates.append(part.strip())
        return max(candidates, key=lambda part: self._coverage(part) + self.signals.answer_weight(part), default="")

    @cached_property
    def asks_for_record(self) -> bool:
        return bool(
            self.scope.unit and not (self.scope.historical or self.scope.comparing or self.scope.alternatives)
            and not self.scope.observed_count
            and not (self.asks_for_code or self.asks_for_date)
            and _TEST_QUERY.search(self.text) and _ASKS_FOR_RECORD.search(self.text)
        )

    def record_preview(self, answer: str, source: str, *, budget: int = 360) -> str:
        """Include a requested acceptance record after ranking, never as another reading."""
        if (not self.asks_for_record or not answer or len(source) > budget or not source.startswith(answer)
                or not self.scope.unit.search(answer) or not source[len(answer):].startswith((". ", ".\n"))):
            return answer
        following = source[len(answer) + 2:].removesuffix(".")
        if not (file := _RECORD_FILE.search(following)):
            return answer
        # A single positive requirement in the very same reply. Do not
        # inherit an adjacent quantity, heading, private path or second file.
        rule = following[:file.start()] + "FILE" + following[file.end():]
        if (not _ACCEPTANCE_RECORD.fullmatch(rule) or _OTHER_RECORD.search(following) or qualifiers(following)
                or set(subject_names(rule)) - {"IDs", "Record", "Save", "Log"}):
            return answer
        return f"{answer}. {following}"

    def count_preview(self, text: str, answer: str, *, budget: int = 360) -> str:
        """Keep a directly related, nonnumeric qualification after a count.

        Only use the next entry in the same list or labelled summary. The
        focused text has already dropped other environments and withdrawn
        evidence. Never recover context from the unfiltered original.
        """
        if not self.cue or self.cue.predicate != _PERSISTENCE or "\n" not in text:
            return answer
        lines = text.splitlines()
        positions = [i for i, line in enumerate(lines) if line.strip().rstrip(".!?") == answer]
        if len(positions) != 1 or positions[0] + 1 >= len(lines):
            return answer
        pos = positions[0]
        first, following = lines[pos], lines[pos + 1]
        header, sep, _ = first.partition(" — ")
        if sep and header.strip() and following.startswith(header + sep):
            current = first[len(header + sep):]
            extra = following[len(header + sep):].strip()
        elif (bullet := _BULLET.match(first)) and following.startswith(bullet[1]):
            current = first[bullet.end():]
            extra = following[bullet.end():].strip()
        else:
            return answer
        if (not extra or re.search(r"[\d|?？]", extra) or not _PERSISTENCE.search(extra)
                or len(answer) + len(extra) + 3 > budget):
            return answer
        topics = tuple(word for word in self.words if not (_MODIFIER.fullmatch(word) or _PERSISTENCE.search(word)))
        shared = _matched_terms(topics, _words(_tokens(current))) & _matched_terms(topics, _words(_tokens(extra)))
        if not shared:
            return answer
        return f"{answer} … {extra}"

    def _project_status(self, line: str, request: str, workspace: str) -> bool:
        """Permit an omitted project name only with two independent topic checks."""
        project, subject = self.signals.project, self.signals.subject
        if not (workspace and project and project.workspace == workspace and subject and request):
            return False
        if any(set(subject_names(subject.sub(" ", part))) - _NEUTRAL_LABELS for part in (line, request)):
            return False
        # Require support in both the statement and its own question, never
        # in a neighboring answer or the title of a multi-task session.
        terms = self.task.terms
        return len(supported_terms(terms, line)) >= 3 and len(supported_terms(terms, request)) >= 2

    def focus(self, text: str, *, title: str, request: str = "", topic: str = "", workspace: str = "") -> str:
        """Use the same value requirements for a summary and for a raw passage."""
        if self.locations:
            observed = lettered_locations(text) or lettered_locations(request)
            if observed and set(observed).isdisjoint(self.locations):
                return ""
        text = self.task.version_evidence(text, request)
        if not text or not self.task.supported_field(text, request):
            return ""
        if self.task.conflicting_subject(text, request):
            return ""
        if not workspace and self.short_name and switched_product(self.short_name, text, request):
            return ""
        if conflicting_validation(self.validation_fields, text):
            return ""
        # Single-word topics can label a long multi-task conversation.
        # For an isolated value, inherit only a more specific named phrase.
        named_topic = self.signals.subject and self.signals.subject.search(topic)
        use_topic = self.scope.alternatives or (named_topic and len(named_topic.group().split()) > 1)
        original = text
        if workspace and self.signals.project:
            text = self.signals.project.focus(text, request, full_name=self.abbreviated[1] if self.abbreviated else "")
            if not text:
                return ""
            if self.localized and (
                names_other_product(self.localized, text) or names_other_product(self.localized, request)
                or not self.signals.project.supports_translation(text, request)
            ):
                return ""
            if self.abbreviated and any(names_other_product(self.abbreviated, value) for value in (text, request)):
                return ""
            original = text
        if workspace and not self.scope.quantitative and self.signals.project:
            context = f"{text} {request}".casefold()
            if not (any(_mentions(context, word) for word in self.words if word not in _GENERIC_LINK)
                    or self.signals.shared_topic(text)):
                return ""
        if self.scope.current and self.scope.unit and not self.scope.historical:
            original = text = self.task.applicable_now(text)
        if (self.asks_for_date and workspace and not self.scope.historical and not _DATE_VALUE.search(text)
                and (unknown := self.task.unavailable(text, "", request)) and _DATE_FIELD.search(unknown)
                and self._project_status(unknown, request, workspace)
                and (not self.asks_for_event_date or (_EVENT.search(unknown) and not _OTHER_EVENT.search(unknown)))):
            return replace(self.scope, unit=None).focus(unknown, request=request)
        text = self.scope.focus(text, request=request, topic=workspace or (topic if use_topic else ""))
        # A focused quantity can lose the adjoining rollback. Only restore a
        # complete, single-setting denial, never arbitrary surrounding text.
        if (text and text != original and ("설정" in request or "set " in request.casefold())
                and (attempt := parse_setting_assignment(request)) and failed_assignment(original, attempt)):
            return " ".join(original.splitlines())
        if not text and self._terminal_followup(original, request):
            text = replace(self.scope, requested=frozenset()).focus(original, request=request)
        if text and len(self.reading) >= 3:
            text = "\n".join(
                part for part in text.splitlines() if matches_measurement_label(self.reading, part, request)
            )
        if text and self.scope.observed_count:
            text = "\n".join(part for part in text.splitlines() if self._attributed_count(part, request))
        allow_status = (
            self.scope.unit and not self.scope.alternatives
            and not self.asks_for_code and not self.asks_for_date and not self.part_field
        )
        if (not text and allow_status and not self.scope.historical
                and self.task.withdrawn_measurement(original)):
            return replace(self.scope, unit=None).focus(original, request=request)
        if text and workspace and self.scope.unit and not self.scope.alternatives:
            text = "\n".join(
                part for part in text.splitlines()
                if self.metric.supports(part, request, self.scope.unit)
                or (use_topic and self.signals.subject.search(topic))
            )
        if allow_status and not self.scope.percentiles:
            # A value rejected for its subject must not open a less
            # restrictive second route through a different sentence.
            conflicting_value = not text and self.scope.names and self.scope.unit.search(original)
            if unknown := self.task.unavailable(original, text, request):
                subject = self.signals.subject
                direct = not subject or subject.search(unknown)
                # A different location's number is separable only when the
                # missing location is explicit and the request names the project.
                distinct = (subject and (direct or subject.search(request)) and self.scope.explicit_coordinate(unknown))
                if (not conflicting_value or distinct) and (
                        direct or (not text and self._project_status(unknown, request, workspace)
                                   and self.metric.supports(unknown, request, self.scope.unit))):
                    return replace(self.scope, unit=None).focus(unknown, request=request)
        if not text and self.supplemental_words and not self.scope.unit.search(original):
            # This distinct detail must be supported in a single statement.
            # No value of the primary unit may re-enter through this route.
            # Extractive summaries may store one sentence per line. Stop
            # at a paragraph, heading or question before linking sentences.
            for paragraph in re.split(r"\n\s*\n|(?=^#{1,6}\s)|(?<=[?？])", original, flags=re.M):
                clauses = list(_assertions(paragraph))
                for index, part in enumerate(clauses):
                    if len(self.supplemental_words & _words(_tokens(part))) < 2:
                        continue
                    # A condition and the duration of the resulting action
                    # belong together. Don't append another number or subject.
                    if _CONDITION.search(part) and index + 1 < len(clauses):
                        following = clauses[index + 1]
                        if (_DURATION_LIMIT.search(following) and not re.search(r"\d", following)
                                and not qualifiers(following) and not subject_names(following)):
                            return f"{part}. {following}"
                    return part
            return ""
        if self.part_field:
            return next((
                part for part in _assertions(text)
                if self.part_field.search(part) and (_PART_ID.search(part) or _UNDECIDED.search(part))
            ), "")
        if self.signals.medium:
            # Preserve an explicit "not tested" statement without borrowing
            # the timing from a different delivery channel beside it.
            text = self.signals.channel_evidence(_CLAUSE.split(text), request)
        if self.asks_for_date:
            for sentence in _dated_clauses(text):
                if not _DATE_VALUE.search(sentence):
                    continue
                for clause in self.scope.literal_parts(sentence, request, original):
                    if (self._date_clause(title, clause) and self._same_subject(clause, title, request)
                            and (selected := self._event_date(clause))):
                        return selected
            return ""
        if self.asks_for_code:
            candidates = (
                clause for sentence in _dated_clauses(text) if _CODE_VALUE.search(sentence)
                for clause in self.scope.literal_parts(sentence, request, original)
                if _CODE_VALUE.search(clause) and self._same_subject(clause, title, request)
            )
            return max(candidates, key=self._coverage, default="")
        return text

    def _same_subject(self, clause: str, title: str, request: str) -> bool:
        """A named date/code from another system cannot borrow the topic from a title."""
        subject = self.signals.subject
        if not subject or subject.search(clause):
            return True
        if not (subject.search(title) or subject.search(request)):
            return False
        return not (set(subject_names(clause)) - _NEUTRAL_LABELS)

    def match(self, hit: RetrievalHit) -> _Match | None:
        # Atom snippets append a provenance preview. It does not describe the evidence.
        snippet = hit.snippet.rsplit(" [evidence: ", 1)[0] if hit.source_type == "atom" else hit.snippet
        original = hit.search_text or snippet
        subject = self.signals.subject
        workspace = hit.workspace_hint if subject and subject.fullmatch(hit.workspace_hint) else ""
        text = self.focus(original, title=hit.title, request=hit.title if hit.turn_order else "",
                          topic=hit.subject_hint, workspace=workspace)
        if not text:
            return None
        title = _tokens(hit.title)
        raw_words = {token.casefold() for token in [*_tokens(text), *title]}
        if self.locations:
            raw_words.update(lettered_locations(text))
            raw_words.update(lettered_locations(hit.title))
        words = _words(list(raw_words))
        exact_ids = len(self.identifiers.intersection(raw_words))
        anchored = bool(subject and (workspace or hit.subject_hint or subject.search(hit.title) or subject.search(text)))
        if self.requires_identifier and not exact_ids and not (
            anchored and len(self.identifiers) == 1 and subject.fullmatch(next(iter(self.identifiers)))
        ):
            return None
        matched = _matched_terms(self.words, words)
        support = self.signals.corroboration(text, hit.title if hit.turn_order else "")
        indirect = 0
        if hit.turn_order and not subject and not self.cue:
            support += self.task.support(text, hit.title)
            indirect = self.indirect_support(text, hit.title)
            support += indirect
        if not matched and not (anchored and (support or self.scope.quantitative)):
            return None
        if hit.turn_order and len(self.words) >= 4 and len(matched) < 2 and not (exact_ids or anchored or indirect):
            # Korean compounds may be written either as one word or with
            # spaces. Keep the two independent anchors required above.
            if not self.task.terms or not (
                self.task.supports_topic(text, hit.title)
                or (self.scope.unit and self.task.explains_value(text, original))
            ):
                return None
        answer = self.answer_clause(text)
        best = max(
            text.splitlines(), key=lambda part: self._coverage(part) + self.signals.corroboration(part),
        ) if hit.turn_order or text != original or self.scope.unit else text
        if self.scope.quantitative and (self.scope.comparing or (self.scope.historical and not self.scope.earliest)):
            snippet = make_snippet(text, self.terms)
        elif self.scope.alternatives:
            snippet = make_snippet(text, self.terms)
        elif self.scope.unit and (value := self.scope.unit.search(best)):
            snippet = make_snippet(best, [value.group().casefold()])
        elif self.asks_for_date or self.asks_for_code:
            value = (_DATE_VALUE if self.asks_for_date else _CODE_VALUE).search(text)
            if value is None and not self.asks_for_date:
                return None
            snippet = make_snippet(text, [value.group().casefold()] if value else self.terms)
        elif exact_ids and not anchored and not self.identifiers.intersection(token.casefold() for token in _tokens(snippet)):
            snippet = make_snippet(text, sorted(self.identifiers.intersection(raw_words)))
        elif answer:
            snippet = make_snippet(answer, self.terms)
        elif hit.turn_order or text != original:
            snippet = make_snippet(best, self.terms)
        else:
            snippet = hit.snippet

        markers = sum(bool(pattern.search(text)) for pattern in self.markers)
        markers += self.scope.count_match(text)
        title_words = _words(title)
        title_match = len(_matched_terms(self.words, title_words))
        if hit.turn_order:
            # Words scattered across an entire report are weaker evidence
            # than the same words in one sentence or labelled table row.
            coverage = (len(matched) + self._coverage(best)) / 2
        else:
            coverage = len(matched)
        score = coverage + 2 * exact_ids + 2 * markers + 0.15 * title_match + self.signals.answer_weight(answer)
        if hit.turn_order:
            score += support + (2 if anchored else 0)
            if subject and self.task.explains_incident(text):
                score += 2
            if anchored and self.signals.revision(text) and self.temporal >= 0:
                score += 2
        return _Match(hit, score, snippet, text, matched)

    def _coverage(self, text: str) -> int:
        words = _words(_tokens(text))
        return len(_matched_terms(self.words, words))

    def turn_preview(self, match: _Match, *, budget: int = 360) -> str:
        """Show complementary statements from one answer, marking omitted material."""
        # The value/date filters have already chosen a precise excerpt. Don't
        # bring a sibling measurement or a proposed value back into the preview.
        if self.scope.quantitative or self.asks_for_code or self.asks_for_date:
            return self.record_preview(match.snippet, match.hit.search_text, budget=budget)
        if self.cue and self.signals.precise_answer(match.snippet):
            return self.count_preview(match.evidence, match.snippet, budget=budget)
        lines = match.evidence.splitlines()
        if len(match.evidence) <= budget and not self.cue and not any(line.startswith("|") for line in lines):
            # Preserve the explanation and qualifications in short answers.
            return " ".join(lines)
        if self.requires_identifier:
            return match.snippet
        if len(lines) < 2 or len(match.snippet) >= budget:
            return match.snippet
        primary = next((i for i, line in enumerate(lines) if match.snippet in line), None)
        if primary is None or len(lines[primary]) > budget:
            return match.snippet
        # Include another line only when it covers something missing, or when
        # adjacent rows of the same table list multiple answers to the request.
        found = [frozenset(term for term in self.words if term in lower) for lower in map(str.casefold, lines)]
        selected = {primary}
        covered = set(found[primary])
        left = budget - len(lines[primary])
        section, separator, _ = lines[primary].partition(" — ")
        qualified = bool(separator and any(cue.search(lines[primary]) for cue in self.signals.cues))
        while len(selected) < 4:
            options = []
            for i, line in enumerate(lines):
                if i in selected or len(line) + 3 > left:
                    continue
                adjacent = qualified and abs(primary - i) <= 2 and line.startswith(section + separator)
                if not found[i] and not adjacent:
                    continue
                extra = found[i] - covered
                distance = min(abs(i - j) for j in selected)
                paired = (
                    distance == 1 and line.count("|") >= 4 and len(found[i]) >= 2
                    and any(abs(i - j) == 1 and lines[j].partition("| |")[0] == line.partition("| |")[0]
                            for j in selected)
                )
                has_state = bool(_STATUS_CELL.search(line))
                cue = self.signals.corroboration(line)
                if not (extra or paired or has_state or cue or adjacent):
                    continue
                options.append((paired, adjacent, len(extra) + cue, len(found[i]), has_state, -distance, -i))
            if not options:
                break
            index = -max(options)[-1]
            selected.add(index)
            covered.update(found[index])
            left -= len(lines[index]) + 3
        if len(selected) < 2:
            return match.snippet
        return " … ".join(lines[i] for i in sorted(selected))

    def _event_date(self, clause: str) -> str:
        """The approval happened on one date, the rollout is scheduled for another."""
        dates = list(_DATE_VALUE.finditer(clause))
        first = dates[0]
        if _APPROVED_ON.search(clause, 0, first.start()):
            if _APPROVAL_DATE.search(self.text):
                return clause[:first.end()]
            if self.asks_for_event_date:
                if len(dates) == 2 and (event := _EVENT_ON.search(clause, first.end(), dates[1].start())):
                    return clause[event.start():]
                return ""
        # Do not offer the first of two indistinguishable dates as a fact.
        return clause if len(dates) == 1 else ""

    def _date_clause(self, title: str, clause: str) -> bool:
        context = f"{title}\n{clause}"
        if not _DATE_VALUE.search(clause):
            return False
        words = _words(_tokens(context))
        subject_terms = len(_matched_terms(self.date_subject, words))
        return (
            subject_terms >= (len(self.date_subject) + 1) // 2
            and (not self.asks_for_event_date or (bool(_EVENT.search(context)) and not _OTHER_EVENT.search(clause)))
            and (not self.asks_for_production_date or bool(_PRODUCTION.search(context)))
            and (not self.asks_for_approved_date or (bool(_APPROVAL.search(clause)) and not _TENTATIVE.search(clause)))
        )


def _prefer_extracts(matches: list[_Match], *, quantitative: bool) -> list[_Match]:
    # Avoid three broad renderings of one packet displacing its actual
    # answers. Preserve legacy facts not covered by its bounded extracts.
    covered: dict[str, set[str]] = {}
    for item in matches:
        if item.hit.turn_order:
            covered.setdefault(item.hit.source_path, set()).update(item.matched)
    return [
        item for item in matches
        if item.hit.turn_order or item.hit.source_type not in {"packet", "unit_summary", "micro_summary"}
        or item.hit.source_path not in covered
        or (not quantitative and item.matched - covered[item.hit.source_path])
    ]


_PROMPT_LINE = re.compile(
    r"^(?:(?:request|then|user|question|task|goal)\s*:|capture the main facts\b|"
    r"preserves (?:\d+ conversational messages|the key artifact context) from\b|"
    r"recover (?:codex thread|claude code session)\b)|[?？]\s*$", re.I,
)


def _independent_fact(item: _Match, covered: set[str], query: KnowledgeQuery) -> bool:
    """A fallback from a modern packet needs information missing from the selected turns.

    A different question in the packet, or two terms spread across
    unrelated requests, cannot supply that information. Retain a specific
    statement, e.g. an identifier from before the bounded turn window.
    """
    unique = item.matched - covered - _GENERIC_LINK
    if not unique:
        return False
    for line in re.split(r"\n| (?=(?:Request|Then|Outcome): )", item.evidence):
        if line.strip() == item.hit.title.strip() or _PROMPT_LINE.search(line.strip()):
            continue
        for part in _CLAUSE.split(line):
            terms = _matched_terms(query.words, _words(_tokens(part)))
            if unique & terms and (len(terms) >= 2 or terms & query.identifiers):
                return True
    return False


def component_questions(text: str, intent: KnowledgeQuery) -> tuple[tuple[str, KnowledgeQuery], ...]:
    """Resolve two explicit requests about one subject independently.

    A location in the first request must not qualify the second. Keep
    quantities, comparisons, and ambiguous fragments in their original form.
    Only the named subject may carry over to the second request.
    """
    unsplit = ((text, intent),)
    subject = intent.signals.subject
    if not subject or intent.localized or intent.scope.quantitative or intent.scope.comparing:
        return unsplit
    parts = _OBJECT_JOIN.split(text)
    if len(parts) != 2 or not _OTHER_OBJECT.search(parts[1]):
        parts = _ASK_JOIN.split(text)
        if intent.temporal < 0 or len(parts) != 2 or not all(_ASK.search(part) for part in parts):
            return unsplit
    left, right = parts
    anchor = subject.search(left)
    if not anchor or any(len(_tokens(subject.sub("", part))) < 3 for part in parts):
        return unsplit
    if not subject.search(right):
        if subject_names(right):
            return unsplit
        right = f"{anchor.group()} {right}"
    questions = tuple((q, replace(KnowledgeQuery.parse(q), abbreviated=intent.abbreviated)) for q in (left, right))
    if any(q.signals.subject != subject or q.scope.quantitative for _, q in questions):
        return unsplit
    return questions


def merge_question_hits(
    rankings: list[list[RetrievalHit]], *, limit: int, per_session: int | None = None,
) -> list[RetrievalHit]:
    """Give each question a first result before considering its second one."""
    if len(rankings) == 1:
        return rankings[0][:max(0, limit)]
    result = []
    seen = set()
    counts = {}
    for rank, row in enumerate(zip_longest(*rankings), start=1):
        for hit in row:
            if hit is None:
                continue
            if len(result) >= limit:
                return result
            passage = hit.source_type == "conversation"
            key = hit.source_path if passage else hit.hit_id
            if key in seen:
                continue
            if passage and per_session is not None:
                session = hit.source_path.rpartition(":")[0]
                if counts.get(session, 0) >= per_session:
                    continue
                counts[session] = counts.get(session, 0) + 1
            seen.add(key)
            result.append(replace(hit, score=round(1 / rank, 6)))
    return result


def rank_knowledge_hits(
    query: KnowledgeQuery, hits: list[RetrievalHit], *, history: bool = False, limit: int | None = None,
    groups: RevisionGroups | None = None,
) -> list[RetrievalHit]:
    query = query.in_workspace({hit.workspace_hint for hit in hits if hit.workspace_hint})
    subject = query.signals.subject
    workspace_paths = {hit.source_path for hit in hits if hit.workspace_hint and subject
                       and subject.fullmatch(hit.workspace_hint)}
    relevant = []
    conflicting = set()
    for hit in hits:
        if (query.inferred_workspace and hit.source_type in {"packet", "unit_summary", "micro_summary"}
                and not (hit.turn_order and hit.workspace_hint)):
            continue
        if not hit.turn_order and hit.source_path in workspace_paths:
            continue
        if hit.turn_order and query.task.conflicting_subject(hit.search_text or hit.snippet, hit.title):
            conflicting.add(hit.source_path)
            continue
        if subject and not (hit.workspace_hint or hit.subject_hint or subject.search(hit.title)
                            or subject.search(hit.search_text or hit.snippet)):
            continue
        candidate = hit if query.requests_examples else _applicable_hit(hit, query.terms)
        if candidate is not None and (match := query.match(candidate)):
            # Multi-turn aggregates do not retain which request supplied
            # a missing subject. Do not let the same abbreviated reading
            # back in after its own request identified different equipment.
            if (not hit.turn_order and groups and groups.sessions and hit.source_path in groups.sessions
                    and len(query.reading) >= 3 and query.reading[-3] not in match.evidence.casefold()):
                continue
            relevant.append(match)
    if conflicting:
        # Whole-packet renderings cannot assign a shared field to one of
        # several otherwise identical subjects. Keep the individual turns.
        relevant = [m for m in relevant if m.hit.turn_order or m.hit.source_path not in conflicting]
    relevant = _prefer_extracts(relevant, quantitative=query.scope.quantitative)
    if query.detailed_question and groups and groups.sessions:
        # Repeating a project name in a packet title is not a substitute
        # for support in the actual reply and its own request.
        relevant = [
            m for m in relevant if m.hit.turn_order or m.hit.source_path not in groups.sessions
            or m.hit.source_type not in {"packet", "micro_summary", "unit_summary"}
            or len(m.matched) >= 2
        ]
    if not subject and len(query.words) >= 3 and groups and groups.sessions:
        # A packet can repeat the prompt in three summaries. A word in
        # each unrelated turn gave that aggregate a higher score than the
        # actual answer. Keep legacy-only documents and unique facts as
        # fallbacks; let the selected response carry the evidence.
        modern = groups.sessions.keys()
        if any(m.hit.turn_order for m in relevant):
            covered = set().union(*(item.matched for item in relevant if item.hit.turn_order))
            relevant = [
                replace(m, score=m.score * 0.3)
                if not m.hit.turn_order and m.hit.source_path in modern
                and m.hit.source_type in {"packet", "micro_summary", "unit_summary"} else m
                for m in relevant
                if (history or m.hit.turn_order or m.hit.source_path not in modern
                    or m.hit.source_type not in {"packet", "micro_summary", "unit_summary"}
                    or _independent_fact(m, covered, query))
            ]
    if subject:
        anchored = [
            m for m in relevant if subject.fullmatch(m.hit.workspace_hint) or m.hit.subject_hint
            or subject.search(m.hit.title) or subject.search(m.evidence)
        ]
        # A generated packet/unit aggregates unrelated requests, duplicating
        # the focused hit and sometimes reintroducing older conclusions.
        selected = {m.hit.source_path for m in anchored if m.hit.turn_order}
        relevant = [
            m for m in anchored
            if m.hit.turn_order or m.hit.source_path not in selected
            or m.hit.source_type not in {"packet", "micro_summary", "unit_summary"}
        ]
    if not history:
        excluded = query.superseded([
            Observation(i, m.evidence, m.hit.title, m.hit.evidence_time, m.hit.source_path,
                        " ".join((m.hit.subject_hint, m.hit.workspace_hint)), order=m.hit.turn_order,
                        original=m.hit.search_text or "", setting_target=m.hit.setting_target)
            for i, m in enumerate(relevant) if m.hit.turn_order
        ], groups)
        retired_paths = {relevant[i].hit.source_path for i in excluded}
        relevant = [
            item for i, item in enumerate(relevant) if i not in excluded and (
                item.hit.turn_order or item.hit.source_path not in retired_paths
                or item.hit.source_type not in {"packet", "unit_summary", "micro_summary"}
            )
        ]
    prefer_new = not history and query.temporal >= 0
    # Compare turns within a packet. Do not prune a separate source just
    # because another session has a more verbose answer.
    if prefer_new and not query.scope.comparing and not query.supplemental_words:
        best: dict[str, float] = {}
        for item in relevant:
            if item.hit.turn_order:
                path = item.hit.source_path
                best[path] = max(item.score, best.get(path, 0))
        fraction = 0.8 if query.scope.single_question and len(query.words) >= 4 else 0.5
        relevant = [
            item for item in relevant
            if not item.hit.turn_order or item.score >= fraction * best[item.hit.source_path]
        ]

    # The time bonus is smaller than a matching term. Never use filesystem times.
    earliest = query.scope.earliest
    if prefer_new or earliest:
        stamps = sorted({m.hit.evidence_time for m in relevant if m.hit.evidence_time is not None}, reverse=earliest)
        bonus = 0.65 if query.temporal > 0 or earliest else 0.18
        boosts = {stamp: bonus * i / max(1, len(stamps) - 1) for i, stamp in enumerate(stamps)}
        relevant = [
            replace(m, score=m.score + boosts.get(m.hit.evidence_time, 0) + (0.2 if m.hit.turn_order else 0))
            for m in relevant
        ]
    direction = -1 if prefer_new else 1 if earliest else 0
    ranked = sorted(relevant, key=lambda m: (
        -m.score, direction * m.hit.turn_order, -m.hit.score,
        source_rank(m.hit.source_type), m.hit.title, m.hit.hit_id,
    ))
    result = []
    for match in ranked[:limit]:
        snippet = query.turn_preview(match) if match.hit.turn_order else match.snippet
        result.append(replace(match.hit, score=round(match.score, 6), snippet=snippet, search_text=None, workspace_hint="",
                              title=query.scope.preview_title(match.hit.title, snippet)))
    return result
