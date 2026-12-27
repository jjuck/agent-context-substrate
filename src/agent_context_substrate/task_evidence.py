"""Query-local proof of effective task changes, including unnamed Korean tasks.

The comparison never changes a stored fact. Only a later, affirmative change
of the requested property can displace evidence from the same task. A broad
topic or an identical directory name alone is insufficient.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cached_property
import re

from .evidence_scope import measurement_mask, qualifiers, response_codes
from .setting_revisions import SettingAssignment, confirmed_assignment, failed_assignment, parse_setting_assignment


_KOREAN = re.compile("[가-힣]")
_WORD = re.compile(r"[가-힣]{2,}|[a-zA-Z][a-zA-Z0-9_.-]+")
_SUFFIX = re.compile(
    r"(?:에서(?:의|는|도|만)?|으로(?:부터|는|도|만)?|(?:한테|에게|에|까지|부터|로)(?:는|도|만)?|"
    r"이라고|이라는|하(?:고|면서|기로|는지|는|려면|는데)|해야|이?랑|이라면|인가요|인가|이었지|였지|[은는이가을를의와과로만도])$"
)
_FILLER = frozenset("""
    오늘 이번 처음 당시 지금 현재 최신 최종 현행 이후 이전 기존 변경 수정 정정 최근 과거 예전 아직 기준 관련
    내용 경우 한번 부탁 결과 필요 대상 요청 작업 기록 적용 대해 대한 어떻게 알려 알려줘 알려주세요 뭐야 무엇
    어떤 어느 얼마 언제 어디 다시 이어서 이제 확인 다음 내용 이유 원인 남은 무엇인지 뭐였어 뭐였지 누가 무슨
    실제 실제로 정리 줘야 하는 해야 했어 해야할 필요한 필요해 있는 쪽에 하나 어떤지 어떻게 그때 프로세스 절차
    왜냐 하면 때만 걸린 되는 건데 그게 였어 거야 기준으로 통해 위해 이건 이걸 쪽의 바뀐 만약
    뒤에 지난번 무슨 했던 했지 했어 했더라 있었지 있어 있어요 하기로 어떻게 해야 합니다 며칠 정도
    why the how what which does was did for and now current latest ms milliseconds seconds minutes
""".split())
_PREDICATE = re.compile(r"(?:나요|네요|어요|해줘|했지|할까|하는지|합니다|입니다|됩니다|습니다|였습니다|했어요)$")
_CLAUSES = re.compile(r"[\n;]+|(?<=[.?!。])\s+")
_RETIRED = re.compile(
    r"폐기|폐지|철회|중단|제거|삭제|취소|무효|폐쇄|없앴|없어졌|더\s*이상.{1,28}않|"
    r"\b(?:retired|withdrawn|revoked|discontinued|removed|no longer)\b", re.I,
)
# Keep the Hangul scan case-sensitive so the engine can skip text that
# does not start with any possible revision marker.
_CHANGED_KO = re.compile(
    r"(?:변경|조정|수정|정정|교체|갱신|폐기|폐지|철회|제거|해제|취소|중단|이관|전환|축소|확대|"
    r"인하|인상|대체|개정|통합|번복|삭제|무효화|확정)(?:했|됐|한|하였|합니|함|됨|된|되었|됩니|해 두)|"
    r"바꿨|바뀌었|바뀌며|바꿔서|넘겼|낮췄|줄였|늘렸|올렸|내렸|없앴|고쳤|되돌렸|"
    r"오늘(?:부터|부로)|이제부터|지금부터|더\s*이상.{1,28}않|"
    r"(?:피드백|의견|요청|수정|정정|변경).{0,30}(?:반영|적용)|(?:대신|이제|앞으로).{1,80}(?:합니다|됩니다|습니다|로\s*결정)|"
    r"(?:기존|종전|이전).{1,45}(?:대신|쓰지\s*않|취소|폐기|철회)"
)
_CHANGED_EN = re.compile(
    r"\b(?:superseded|retired|discontinued|corrected|revoked|replaced|changed|updated|switched|no longer)\b",
    re.I,
)
_PENDING = re.compile(
    r"예정|제안|검토|여부|계획|보류|미확정|미승인|가정|조건부|한다고\s*(?:가정|치면)|"
    r"(?:할|한다|했다|된다|하자|하라|해야|됐다|한다는)면|(?:하지|되진?|한\s*적이)\s*(?:않|못|없)|"
    r"(?:아닙|아니|될까|인가요)|[?？]|(?:볼|말할|확인할|판단할|단정할)\s*수\s*없|"
    r"(?:적|사실|기록|근거|증거|이력)(?:[은는이가])?\s*(?:전혀\s*)?없|"
    r"(?:하세요|하십시오|해\s*주세요|해야\s*합|바랍니다|하기\s*전)|"
    r"\b(?:maybe|if|never|not|would|could|pending|proposed|planned|should)\b",
    re.I,
)
_UNKNOWN = re.compile(
    r"미정|미확정|미확인|미측정|미검증|미기록|알\s*수\s*없|(?:확인|결정|측정|정|검증|기록|산출|집계)하지\s*(?:않|못)|"
    r"(?:통지|통보|전달)받지\s*못|(?:산출|집계)되지\s*않|"
    r"(?:기록|근거|자료|측정값|데이터|결정).{0,10}없|정해지지|확인되지|"
    r"\b(?:unknown|unavailable|unmeasured|not (?:yet )?(?:verified|measured|confirmed|decided|recorded|calculated))\b",
    re.I,
)
_DENIES_UNKNOWN = re.compile(
    r"미(?:정|확정|확인|측정|검증|기록)(?:은|이|이란\s*뜻은)?\s*(?:아니|아닙)|"
    r"(?:않|못)(?:았|했)?(?:던|다는|다는\s*뜻|는|은)\s*(?:것|말|뜻|건)(?:은|이)?\s*(?:아니|아닙)|"
    r"\bnot (?:unknown|unavailable|unmeasured)\b", re.I,
)
_MONEY_QUERY = re.compile(
    r"(?:비용|견적|요금|가격|부담금|수수료|할증|단가|금액|예산|총액|운임|얼마를?\s*내).{0,30}(?:얼마|몇\s*원|정해|확정)|"
    r"얼마.{0,18}(?:내야|부과|유료|청구)|\b(?:how much (?:does|did).{1,48}cost|what (?:is|was) the price)\b", re.I,
)
_MONEY_FIELD = re.compile(r"비용|견적|요금|가격|수수료|예산|단가|금액|총액|할증|운임|price|cost|fee|quote", re.I)
# A missing value carries no unit. Use explicitly named fields to distinguish
# sibling readings about the same equipment, even in a single response.
_STATUS_FIELDS = (
    _MONEY_FIELD,
    re.compile(r"시간|기간|걸리|걸려|며칠|몇\s*(?:초|분|주|개월)|지연|지속"),
    re.compile(r"비율|[가-힣](?:률|율)|퍼센트|%"),
    re.compile(r"크기|용량|메모리|(?<![a-z])(?:[kmgt]i?b|rss)(?![a-z])", re.I),
    re.compile(r"임계[값치]|데시벨|(?<![a-z])db(?![a-z])", re.I),
    re.compile(r"날짜|일자|(?:점검|출시|배포|재개|납품|마감)일"),
)
_DURATION_KIND = re.compile(r"(충전|완충|지속|구동|작동|연속\s*(?:사용|운영))\s*시간")


def _status_fields(text: str) -> frozenset[int]:
    return frozenset(i for i, pattern in enumerate(_STATUS_FIELDS) if pattern.search(text))


def _power_duration(text: str) -> str:
    if match := _DURATION_KIND.search(text):
        return "charge" if match[1] in {"충전", "완충"} else "run"
    return ""


_MONEY_VALUE = re.compile(
    r"(?:\d\s*(?:천|백|만|억|[십백천]만)?\s*(?:원(?!인|본|소)|달러|유로|엔|usd|krw|dollars?|eur|jpy)|"
    r"(?:[$€₩¥]|usd|krw|eur|jpy)\s*\d|무료|무상|추가\s*(?:요금|비용)\s*없|\bfree\b)", re.I,
)
_PRICE_RATE = re.compile(r"\d(?:[\d.,]*\d)?\s*(?:%|퍼센트)")
_DURATION_SUBJECTS = tuple(re.compile(p, re.I) for p in (
    r"보존|보관|저장|남겨|retention|retain\w*|\bkeep\b",
    r"표시|노출|조회|화면|보여|display\w*|visible",
    r"마감|접수|취소|종료|close[sd]?|deadline|cutoff",
    r"만료|기한|유효|expir\w*|validity",
))
_RECIPIENT = re.compile(r"([가-힣]{2,})(?:한테|에게)")
_DISPATCH = re.compile(r"보[냅내냈]|전달|전송|발송|받[는습아]|수신")
_DELIVERY_TARGET = re.compile(r"(?:한테|에게|수신자|받는\s*사람|(?:발송|배포|전송|전달)\s*대상|대상에|수신처|발송처)")
_OWNER = re.compile(r"담당|이름|성명|맡|책임|owner|assigned", re.I)
_WHO = re.compile(r"누구(?:야|였|인가)")
_EXCLUSIVE = re.compile(r"(?:에게|한테|에|으로|로)만\s")
_RECIPIENT_ADDED = re.compile(
    r"(?:수신자|수신인|대상|발송처|수신처)(?:에|으로|로).{1,50}추가(?:했|됐|하였|되었|합니|됨)"
)
# In a reassignment, the noun phrase before the topic/object particle
# identifies the property. The rest of the sentence gives its new value.
_ATTRIBUTE = re.compile(
    r"(?<![가-힣])((?:[가-힣]{2,}\s+){2}[가-힣]{2,})(?:은|는|을|를|이|가)\s+"
)
_ASSIGNMENT = re.compile(r"^[^,;?!]{1,42}?(?:으?로)\s*(?:다시\s*)?(?:바꿨|바뀌|바뀌었|변경|교체|정정|전환|수정|조정)")
_FEEDBACK = re.compile(
    r"이유|까닭|왜|원인|근거[가는]|문제(?:가|점)|(?:어떤|무슨)\s*문제|피하|피했|막으|않기로|안\s*(?:쓰|하)|"
    r"\b(?:why|reason|cause|what problem)\b", re.I,
)
_PRIOR_INCIDENT = re.compile(
    r"(?:문제|오류|충돌|장애|사례|이력)[이가]\s*(?:발생했|있었|있습|있어(?=\s)|반복)|"
    r"\b(?:used to|previously|had already)\b", re.I,
)
_RATIONALE = re.compile(
    r"때문|그래서|위해|없(?:습|어|다)|방지|막기|대신|도록|피하|필요|하려면|과정에서|"
    r"(?:되|하|나|으|라|이|으려|려)면\s|\b(?:because|otherwise|if|prevent|avoid|so that|could|would)\b", re.I,
)
_FOLLOWUP = re.compile(r"이어서|다시\s*(?:시작|작업)|남겨|마저|남은|남았|다음\s*작업|해야\s*해")
_PENDING_TASK = re.compile(r"다음|남았|남은|남겨|마저|남아|추가로|필요|해야|예정|미완료|아직|하기로")
_ELLIPSIS = re.compile(r"(?:이|해당|그|종전|기존)\s*(?:절차|방식|기준|수치|조건|규칙|정책|설정|값|결정|작업|안)")
_VALUE_CONTEXT = re.compile(
    r"^[.。]?[ \t]*(?:\n[ \t]*)?((?:이|해당|그)\s*(?:값|수치|설정|측정값|결과)(?:은|는|을|를|의|이|가)\s+[^.。;?!\n]{2,160})(?:[.。]|\n|$)"
)
_NUMBERED = re.compile(
    r"(?<!\d)\d+\s*(?:호기?|번째|번(?!째|역|시도)|층|채널)|(?<!\w)[A-Za-z]+[-_]\d+(?![A-Za-z0-9])"
)
_OBSERVED = re.compile(
    r"(?<![a-z0-9])\d+(?:[.,:]\d+)?\s*(?:분(?!야|기|류)|일(?!정|반)|개월|시간|시|초|회|건|개|명|ms\b|%)", re.I,
)
_FUTURE = re.compile(r"내일|다음\s*(?:주|달|분기|해|월요일|버전|배포)|추후|앞으로.{0,12}예정|tomorrow|next\s+(?:week|month)", re.I)
_PRESENT = re.compile(r"현재|지금|오늘(?:은|의|까지)|\b(?:currently|today|now)\b", re.I)
_SHIFT = re.compile(r"주간(?!\s*(?:보고|일정|회의|요약))|야간|평일|주말|공휴일|(?:낮|밤)\s*근무(?!자)")
_SHIFT_EVENT = re.compile(
    r"(?:주간|야간|평일|주말|공휴일)(?:조|반|팀)?(?:을|이|이랑)?\s*"
    r"(?:넘겨|지나|끝나|끝난|(?:추가|신설|도입)(?:한|된|하고)\s*(?:다음|후|뒤|이후))"
)
_RULE_WITHDRAWAL = re.compile(
    r"(?:기존|종전|이전|당초|승인했던|하던)([^.!?;\n]{0,40}?)"
    r"(?:폐지|폐기|철회|취소|무효화|해제)(?:했|됐|되었|하였|합니|됨|함)"
)
_RULE_NOUNS = frozenset("기한 시각 기간 시간 규칙 규정 조건 설정 정책 지침 안내 방식 절차".split())
_RULE_VALUE = re.compile(r"기한|시각|기간|기준|정책|규정|설정|승인|확정|결정|허용|금지|한도|제한")
_CANCELLED = re.compile(
    r"(?:폐지|폐기|철회|취소|무효화)(?:했|됐|되었|하였|합니|됨|함)(?:습니다|어요|다)?[.。]?\s*$"
)
_ADOPTED = re.compile(
    r"(?:적용|채택|사용|허용|거부|차단|금지|유지|변경|수정|설정)(?:했습니다|합니다|됐습니다|함)|"
    r"(?:바꿨|바뀌었)습니다|바꿉니다"
)
_RELEASE = re.compile(
    r"(?<![a-z0-9.])(?:v\d+(?:\.\d+){1,3}|\d+\.\d+\.\d+)(?![a-z0-9]|\.\d)|"
    r"(?<!\d)(?:(?:19|20)\d\d년\s*)?\d{1,2}월\s*개정", re.I,
)
_ASSIGNED_TIME = re.compile(
    r"(?<![a-z0-9_-])([a-z][a-z0-9_-]+)\s*[=:]\s*(\d+)\s*(ms|s|h)(?![a-z0-9])", re.I,
)
_ENDPOINT = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3}):(\d{1,5})(?!\d)")
_SYMBOL = re.compile(r"(?<![a-z0-9_-])[a-z][a-z0-9]*(?:[_-][a-z0-9]+)+(?![a-z0-9_-])", re.I)
_EXPLANATION = re.compile(r"(?:기억|헷갈|착각).{0,28}(?:확인|물어|질문)")
_SETTING_OWNER = re.compile(
    r"(?<![\w-])([a-z][\w-]*?|[가-힣]{2,}?)(?:의)?\s+(풀|큐|클러스터|노드|서버|그룹|작업자|"
    r"pool|queue|cluster|node|server|group|worker)(?![a-z])", re.I,
)
_TOPIC = re.compile(r"^(?:(?:현재|지금|최근|최신|기존|이전|초기|최종|당시)\s+)*([가-힣]{2,})\s+([가-힣]{2,})(?=\s|[.,?!]|$)")
_SCHEDULE = re.compile(r"일정|예정|바뀐|변경될|개정될|다음\s*(?:주|달|버전)|확정된|scheduled|upcoming", re.I)
_EXACT_FIELDS = tuple((re.compile(question, re.I), re.compile(answer, re.I)) for question, answer in (
    (r"전화번호|연락처|phone number", r"(?:\d[- ()]*){7,}|\[redacted|가려|비공개|마스킹"),
    (r"(?:메일|이메일)\s*주소|e-?mail address", r"\S+@\S+|\[redacted|가려|비공개|마스킹"),
    (r"(?:포트|port)\s*(?:번호|number|몇\s*번)", r"(?<!\d)\d{2,5}(?!\d)"),
    (r"담당자\s*(?:이름|성명)", _OWNER.pattern),
))

# A version reading needs an asserted value or an explicit lack of that
# field. Equipment names, observed behavior, and other numbers are insufficient.
_VERSION_FIELD = re.compile(r"\b(?:version\b|ver\b\.?)|버전", re.I)
_VERSION_IDENTIFIER = re.compile(r"\b(?:version|build)\s+(?:number|id|no)\b|(?:버전|빌드)\s*(?:번호|ID)", re.I)
_BUILD_FIELD = re.compile(r"\bbuild\b(?:\s+(?:id\b|number\b|no\b\.?))?|빌드(?:\s*(?:번호|아이디|ID))?", re.I)
_FIRMWARE = re.compile(r"\b(?:firmware|fw)\b|펌웨어", re.I)
_SOFTWARE = re.compile(
    r"\b(?:software|application|app|program|driver|kernel|os|api)\b|"
    r"소프트웨어|프로그램|애플리케이션|앱|드라이버|운영체제",
    re.I,
)
_OS = re.compile(r"(?<![a-z0-9])(?:operating\s+system|os)(?![a-z0-9])|운영\s*체제", re.I)
_PLATFORM = re.compile(
    r"(?<![a-z0-9])(?:"
    r"(?P<macos>mac\s*os(?:\s*x)?|os\s*x|맥\s*(?:os|오에스))|"
    r"(?P<windows>windows|윈도[우스])|(?P<linux>linux|리눅스)|"
    r"(?P<android>android|안드로이드)|(?P<ios>ios|아이오에스))(?![a-z0-9])",
    re.I,
)
_OS_BUILD_LINK = re.compile(r"^\s+of\s+(?:(?:the|an?)\s+)?", re.I)
_OS_FIELD_PREFIX = re.compile(r"[\s의-]*(?:(?:exact|full|current|installed|reported)\s+)*$", re.I)
_INSTALLED = re.compile(r"\b(?:installed|running|deployed)\b|설치|구동|배포", re.I)
_VERSION_ASK = re.compile(
    r"\b(?:what|which)\b|^\s*(?:please\s+)?(?:check|report|identify|confirm|look up)\b|"
    r"\b(?:version|build(?:\s+(?:id|number))?)\s*[?？]\s*$|"
    r"(?:무엇|뭐|어느|어떤|몇)\s*(?:번|버전|이|야|가|인가|인지|였)?|"
    r"(?:버전|빌드)(?:\s*(?:번호|ID))?(?:은|는|을|를)?\s*(?:확인|알려|조회|[?？]|$)",
    re.I,
)
_VERSION_NON_VALUE = re.compile(
    r"^\s*(?:how|why|when)\b|\b(?:what|which)\s+(?:changed|features?|fix(?:es)?|errors?|problems?|issues?|"
    r"improvements?|commands?|steps?)\b|\bhow to\b|\b(?:to|can we|do we|can i|do i)\s+build\b|"
    r"\b(?:since|from|before|starting with)\s+(?:what|which)\s+version\b|"
    r"\b(?:what|which)\s+version\s+(?:introduced|added|fixed|supports?)\b|"
    r"어떻게|왜|언제|방법|절차|차이|이유|원인|(?:바뀐|변경된)\s*(?:점|사항)|수정\s*내용|"
    r"버전\s*(?:부터|이후|이상|미만|이하|까지)",
    re.I,
)
_VALUE_CONNECTOR = (
    r"\s*(?:(?:currently installed|installed|in use)\s+)?"
    r"(?:(?:is|was|reads|shows)\s+(?:currently\s+)?|(?:은|는|이|가)(?:\s+|(?=[^\s가-힣]))|[:=]\s*)?"
    r"\s*[\x60\"']?"
)
_VERSION_TOKEN = (
    r"(?:v\s*\d+(?:\.\d+){0,4}|\d+(?:\.\d+){0,4})(?:[-+][a-z0-9]+(?:[.-][a-z0-9]+)*)?"
    r"(?![a-z0-9]|\.\d)"
)
_BUILD_TOKEN = r"(?=[a-z0-9._-]*\d)[a-z0-9]+(?:[._-][a-z0-9]+)*(?![a-z0-9]|\.\d)"
_STRONG_VERSION_TOKEN = re.compile(
    r"(?<![a-z0-9.])(?:v\s*\d+(?:\.\d+)*|\d+\.\d+(?:\.\d+)*)(?![a-z0-9]|\.\d)",
    re.I,
)
_VERSION_UNAVAILABLE = re.compile(
    r"\b(?:no (?:(?:firmware|software|os|operating system) )?(?:record(?:ed)?|version|build)|"
    r"(?:do not|don['’]t|does not|doesn['’]t|did not|didn['’]t)\s+have|"
    r"not (?:yet )?(?:known|available|listed|logged|documented|"
    r"captured|recorded|verified|confirmed|determined)|(?:cannot|could not|couldn't|unable to)\s+"
    r"(?:verify|determine|identify|confirm|read|find|retrieve))\b|"
    r"(?:확인|파악|조회|식별)(?:이|가)?\s*(?:불가|어려|할\s*수\s*없|되지\s*않)|"
    r"(?:표시|기록|공개|확보)(?:가|이|는)?\s*(?:되지\s*않|없|하지\s*(?:않|못))",
    re.I,
)
_VERSION_SPECULATIVE = re.compile(
    r"\b(?:example|sample|placeholder|planned|proposed|scheduled|pending|might|maybe|could be|would be|"
    r"will (?:be|run|deploy|install)|(?:should|must) (?:be|run|deploy|install)|"
    r"failed to (?:install|deploy|run)|(?:installation|deployment) failed)\b|"
    r"예시|가정|추측|후보|예정|할\s*계획|해야|인\s*듯|일\s*듯|(?:설치|배포)(?:에)?\s*실패|[?？]",
    re.I,
)
_VERSION_VALUE_NEGATION = re.compile(
    r"\b(?:not|never|isn't|wasn't|aren't)\b|(?:아니|아닙|설치되지\s*않|사용하지\s*않|적용되지\s*않)",
    re.I,
)
_VERSION_CLAUSES = re.compile(r"[\n;]+|(?<=[?!。])\s+|(?<!\bno\.)(?<!\bver\.)(?<=\.)\s+(?!\d)", re.I)
_VERSION_CONTRAST = re.compile(r"(?:,\s*|\s+)(?:but|however|whereas)\s+|,\s*(?:다만|하지만|반면)\s*", re.I)
_VERSION_TEST = re.compile(r"\b(?:tests?|tested|verification|validation|checks?)\b|테스트|검수|검증|점검", re.I)
_VERSION_TEST_NOT_RUN = re.compile(
    r"\b(?:no one|nobody)\s+has\s+(?:yet\s+)?(?:run|done|performed|completed|tested)\b|"
    r"\b(?:we|they)\s+have\s+not\s+(?:yet\s+)?(?:run|done|performed|completed|tested)\b|"
    r"\b(?:has|have|was|were)\s+not\s+(?:yet\s+)?(?:been\s+)?(?:run|performed|completed)\b|"
    r"(?:테스트|검수|검증|점검)(?:은|는|이|가|을|를)?\s*(?:아직\s*)?(?:하지\s*않|실시하지\s*않|진행되지\s*않|미실시)",
    re.I,
)
_SIBLING_VERSION = re.compile(
    r"\b(?:asset\s+tag|serial\s+number|inventory\s+(?:tag|id)|app(?:lication)?|browser|driver|firmware)\b|"
    r"자산\s*태그|일련번호|재고\s*번호|앱|브라우저|드라이버|펌웨어", re.I,
)
_OTHER_VERSION_DEVICE = re.compile(
    r"\b(?:another|different|other|spare|backup)\s+(?:device|host|machine|laptop|workstation|terminal|environment)\b|"
    r"(?:다른|별도|예비)\s*(?:장비|기기|단말|노트북|컴퓨터|환경)",
    re.I,
)
_VERSION_DEVICE = re.compile(
    r"\b(?:device|unit|laptop|machine|host|terminal|node|workstation)\s+(?:[a-z]?\d+|[a-z])\b|"
    r"(?<!\d)\d+\s*(?:번(?!째|역|시도)|호기?|채널)",
    re.I,
)
_STATUS_AFTER_FIELD = re.compile(
    r"[\s:=\-은는이가]*(?:(?:is|was|were|are|has|have|had|been|still|currently|remains)\s+)*",
    re.I,
)
_STATUS_BEFORE_FIELD = re.compile(
    r"\s+(?:(?:the|an?|recorded|reported|installed|firmware|software|os|operating system)\s+)*", re.I,
)
_VERSION_GENERIC = frozenset("""
    firmware fw software application app program driver kernel os api build version ver number
    installed install deployed deploy running runs run used use current latest is was did does it
    on of at to in from that reads check confirm report identify determine has please
    could unable not verified verify no currently recorded known
    펌웨어 소프트웨어 앱 프로그램 애플리케이션 드라이버 운영체제 빌드 버전 설치 설치한 설치된
    구동 구동되는 조회 확인 무엇 여부 번호 아이디 무엇인지 알려줘 사용 적용 실행
""".split())
_VERSION_TARGET = re.compile(
    r"\b(?:on|in|for|of)\s+(?:(?:the|an?)\s+)?([^?!,.;\n]+?)"
    r"(?=\s+(?:that|which|where|is|was|are|does|did|runs|running|installed)\b|[?!,.;\n]|$)",
    re.I,
)


def _platforms(text: str) -> frozenset[str]:
    return frozenset(match.lastgroup for match in _PLATFORM.finditer(text))


def _os_field(text: str, field: re.Match[str]) -> bool:
    for pattern in (_OS, _PLATFORM):
        before = text[:field.start()]
        if any(_OS_FIELD_PREFIX.fullmatch(before[match.end():]) for match in pattern.finditer(before)):
            return True
        after = text[field.end():]
        if (link := _OS_BUILD_LINK.match(after)) and pattern.match(after, link.end()):
            return True
    return False


def _version_devices(text: str) -> frozenset[str]:
    return frozenset(re.sub(r"\s+", "", match.group().casefold()) for match in _VERSION_DEVICE.finditer(text))


@dataclass(frozen=True)
class _VersionRequest:
    field: re.Pattern[str]
    firmware: bool
    software: bool
    anchors: frozenset[str]
    target: frozenset[str]
    system: bool
    platforms: frozenset[str]
    devices: frozenset[str]

    @classmethod
    def parse(cls, text: str) -> _VersionRequest | None:
        version = _VERSION_FIELD.search(text)
        build = _BUILD_FIELD.search(text)
        if not (version or build):
            return None
        if not _VERSION_ASK.search(text) or _VERSION_NON_VALUE.search(text):
            return None
        firmware = bool(_FIRMWARE.search(text))
        software = bool(_SOFTWARE.search(text))
        # A software identifier is not a document variant or build procedure.
        if not (firmware or software or _INSTALLED.search(text) or _VERSION_IDENTIFIER.search(text)):
            return None
        if version and (not build or version.start() < build.start()):
            field, mention = _VERSION_FIELD, version
        else:
            field, mention = _BUILD_FIELD, build
        suffix = text[mention.end():]
        token = _BUILD_TOKEN if field is _BUILD_FIELD else _VERSION_TOKEN
        # A version named in the request may qualify another property.
        if suffix.startswith("의") or re.match(_VALUE_CONNECTOR + token, suffix, re.I):
            return None
        target = ""
        if named := _VERSION_TARGET.search(suffix):
            target = named[1]
        elif _KOREAN.search(text):
            component = _FIRMWARE.search(text) or _SOFTWARE.search(text) or mention
            target = " ".join(text[:component.start()].split()[-4:])
        return cls(field, firmware, software, task_terms(text) - _VERSION_GENERIC, task_terms(target) - _VERSION_GENERIC,
                   _os_field(text, mention), _platforms(text), _version_devices(text))

    @staticmethod
    def _unavailable(clause: str, field: re.Match[str]) -> bool:
        if _DENIES_UNKNOWN.search(clause):
            return False
        for pattern in (_VERSION_UNAVAILABLE, _UNKNOWN):
            for status in pattern.finditer(clause):
                if status.start() >= field.end() and _STATUS_AFTER_FIELD.fullmatch(clause[field.end():status.start()]):
                    return True
                if status.end() <= field.start() and _STATUS_BEFORE_FIELD.fullmatch(clause[status.end():field.start()]):
                    return True
                if status.start() < field.start() < status.end() and status.group().lower().startswith("no "):
                    return True
        return False

    def focus(self, text: str, request: str) -> str:
        if self.system and self.platforms and (status := self._os_status(text, request)):
            return status
        source_terms = supported_terms(self.anchors, text)
        request_field = self.field.search(request)
        requested_devices = _version_devices(request) if self.system else frozenset()
        reply = (
            request_field
            and (not self.firmware or _FIRMWARE.search(request))
            and (not self.system or _os_field(request, request_field))
            and (not self.platforms or not _platforms(request) - self.platforms)
            and (not self.devices or not requested_devices - self.devices)
            and (self.target <= supported_terms(self.target, request) if self.target
                 else not self.anchors or supported_terms(self.anchors, request))
        )
        token = _BUILD_TOKEN if self.field is _BUILD_FIELD else _VERSION_TOKEN
        token_pattern = re.compile(token, re.I)
        evidence = []
        confirmed = []
        expected_devices = self.devices or (requested_devices if reply else frozenset())
        mixed_platforms = self.system and self.platforms and _platforms(text) - self.platforms
        mixed_devices = self.system and (
            _OTHER_VERSION_DEVICE.search(text) or self.devices and _version_devices(text) - self.devices
        )
        for part in _VERSION_CLAUSES.split(text):
            clause = part.strip()
            if not clause or _VERSION_SPECULATIVE.search(clause):
                continue
            direct = supported_terms(self.anchors, clause)
            if source_terms and not (direct or reply):
                continue
            field = self.field.search(clause)
            local_platforms = _platforms(clause)
            if self.system and (_SIBLING_VERSION.search(clause) or (field and not _os_field(clause, field))):
                continue
            if self.platforms and local_platforms - self.platforms:
                continue
            if mixed_platforms and not local_platforms:
                continue
            if mixed_devices and (not self.devices or _version_devices(clause) != self.devices):
                continue
            if self.system and expected_devices and _version_devices(clause) - expected_devices:
                continue
            if self.target and self.target - supported_terms(self.target, clause):
                # Inherit a specifically identified device only for an
                # abbreviated answer, never for another named device.
                prefix = clause[:field.start()] if field else ""
                if not reply or task_terms(prefix) - _VERSION_GENERIC:
                    continue
            local_firmware = _FIRMWARE.search(clause)
            if (self.firmware and not local_firmware and _SOFTWARE.search(clause)
                    or self.software and not self.firmware and local_firmware):
                continue
            if self.firmware and not local_firmware and not reply:
                continue
            # A different version/build field in a reply is never a
            # substitute for the requested one.
            different_field = (_VERSION_FIELD if self.field is _BUILD_FIELD else _BUILD_FIELD).search(clause)
            if not field and different_field:
                continue
            if field and self._unavailable(clause, field):
                if self.system and re.search(r"\d", clause):
                    continue
                evidence.append(clause)
                continue
            bare = clause.strip("\x60'\". \t")
            if not field and reply and not _DENIES_UNKNOWN.search(clause) and (
                _UNKNOWN.fullmatch(bare) or _VERSION_UNAVAILABLE.fullmatch(bare)
            ):
                evidence.append(clause)
                continue
            if _VERSION_VALUE_NEGATION.search(clause):
                continue
            if field and re.match(_VALUE_CONNECTOR + token, clause[field.end():], re.I):
                (confirmed if self.system else evidence).append(clause)
                continue
            if not field and reply and (
                token_pattern.fullmatch(bare) or (_INSTALLED.search(clause) and _STRONG_VERSION_TOKEN.search(clause))
            ):
                (confirmed if self.system else evidence).append(clause)
        return "\n".join(confirmed or evidence)

    def _os_status(self, text: str, request: str) -> str:
        """Connect a missing OS value to an explicit lack of a test on that platform."""
        if len(self.platforms) != 1:
            return ""
        parts = [part.strip() for clause in _VERSION_CLAUSES.split(text)
                 for part in _VERSION_CONTRAST.split(clause) if part.strip()]
        request_field = self.field.search(request)
        bound_request = (
            request_field and _os_field(request, request_field) and _platforms(request) == self.platforms
        )
        token = _BUILD_TOKEN if self.field is _BUILD_FIELD else _VERSION_TOKEN
        request_devices = _version_devices(request)
        if self.devices and request_devices - self.devices:
            return ""
        for clause in parts:
            field = self.field.search(clause)
            if (field and _os_field(clause, field) and not _platforms(clause) - self.platforms
                    and not _OTHER_VERSION_DEVICE.search(clause) and not _SIBLING_VERSION.search(clause)
                    and not _VERSION_SPECULATIVE.search(clause) and not _VERSION_VALUE_NEGATION.search(clause)
                    and re.match(_VALUE_CONNECTOR + token, clause[field.end():], re.I)):
                # A reported value in the same answer makes a no-value
                # explanation ambiguous. Let the individual clause gates decide.
                return ""
        tests = [
            i for i, clause in enumerate(parts)
            if _platforms(clause) == self.platforms and _VERSION_TEST.search(clause)
            and _VERSION_TEST_NOT_RUN.search(clause) and not _VERSION_SPECULATIVE.search(clause)
            and not _OTHER_VERSION_DEVICE.search(clause) and not _SIBLING_VERSION.search(clause)
            and not re.search(r"\d", clause)
        ]
        for i, clause in enumerate(parts):
            field = self.field.search(clause)
            local = _platforms(clause)
            clause_devices = _version_devices(clause)
            if (not field or not _os_field(clause, field) or local - self.platforms
                    or _OTHER_VERSION_DEVICE.search(clause) or _SIBLING_VERSION.search(clause)
                    or (request_devices and clause_devices - request_devices)
                    or _VERSION_SPECULATIVE.search(clause) or re.search(r"\d", clause)
                    or not self._unavailable(clause, field)):
                continue
            for check in tests:
                span = " ".join(parts[min(i, check):max(i, check) + 1])
                devices = _version_devices(span)
                if self.devices and self.devices != (devices or request_devices):
                    continue
                if devices and request_devices and devices != request_devices:
                    continue
                if ((local or bound_request) and not _platforms(span) - self.platforms
                        and not _OTHER_VERSION_DEVICE.search(span)):
                    return "\n".join(parts[n] for n in sorted({i, check}))
            # A status clause that names the operating system can stand
            # on its own, but it cannot borrow a different device's context.
            if local == self.platforms and (
                not self.devices or self.devices == (clause_devices or request_devices)
            ):
                return clause
        return ""


def _stem(word: str) -> str:
    stem = _SUFFIX.sub("", word)
    return stem if len(stem) >= 2 else word


def task_terms(query: str) -> frozenset[str]:
    return frozenset(
        stem for word in _WORD.findall(query.casefold())
        if word not in _FILLER and not _PREDICATE.search(word)
        and (stem := _stem(word)) not in _FILLER and not qualifiers(stem)
    )


def _setting_labels(text: str) -> frozenset[tuple[str, str]]:
    # Keep the last separator in the family so e.g. node_1 and node-2
    # are not assumed to use the same naming convention.
    return frozenset(
        (name[:1 + max(name.rfind("-"), name.rfind("_"))], name)
        for name in _SYMBOL.findall(text.casefold())
    )


def supported_terms(terms: frozenset[str], text: str) -> frozenset[str]:
    lower = text.casefold()
    return frozenset(t for t in terms if t in lower)


def different_step(terms: frozenset[str], earlier: str, later: str) -> bool:
    """Broad common words cannot retire a more specific step of the query."""
    if not terms:
        return False
    matched = supported_terms(terms, earlier)
    return len(matched - supported_terms(terms, later)) >= 2


def _changed(text: str) -> bool:
    return bool(_CHANGED_KO.search(text) or _CHANGED_EN.search(text))


def _effective(clause: str) -> bool:
    return bool(_changed(clause) and not _PENDING.search(clause))


def shift(text: str, request: str) -> frozenset[str]:
    return frozenset(_SHIFT.findall(text) or _SHIFT.findall(request))


def _revocation_topic(row: Observation) -> frozenset[str] | None:
    """Return the subject of a nearby retraction, empty for 'the previous rule'."""
    text = row.original or row.body
    if len(text) > 480 or not _RULE_WITHDRAWAL.search(text):
        return None
    # The original is available only for checking a retraction next to
    # the focused value. A separate paragraph cannot change its meaning.
    # Extractive summaries put a line break after each selected sentence.
    for paragraph in re.split(r"\n\s*\n|(?=^#{1,6}\s)", text, flags=re.M):
        clauses = _CLAUSES.split(paragraph)
        for i, clause in enumerate(clauses):
            for part in re.split(r",\s*", clause):
                match = _RULE_WITHDRAWAL.search(part)
                if not match or _PENDING.search(part) or _FUTURE.search(part):
                    continue
                if any(c.rstrip(".") in row.body for c in clauses[max(0, i - 1):i + 2] if c.strip()):
                    return task_terms(match[1]) - _RULE_NOUNS
    return None


def _topic(text: str) -> tuple[str, str] | None:
    """Leading modifier and head noun, e.g. 검사 컨베이어 or 포장 컨베이어."""
    match = _TOPIC.match(text)
    if not match:
        return None
    modifier, noun = match[1], _stem(match[2])
    # A topicalized word ("밸브는 ...") starts its own clause, it is
    # not a modifier of the next noun. Generic state words are not names.
    if (_stem(modifier) != modifier or modifier in _FILLER or noun in _FILLER
            or noun in {"상태", "상황", "설정", "정보", "방식", "기준"} or _PREDICATE.search(noun)
            or qualifiers(modifier)):
        return None
    return modifier, noun


def different_subjects(earlier: str, later: str) -> bool:
    if not earlier or not later or earlier == later:
        return False
    first, second = _topic(earlier), _topic(later)
    return bool(first and second and first[1] == second[1] and first[0] != second[0])


def _scope(text: str, request: str) -> tuple:
    return (
        qualifiers(text) or qualifiers(request),
        frozenset(_NUMBERED.findall(text) or _NUMBERED.findall(request)),
    )


@dataclass(frozen=True)
class Observation:
    index: int
    body: str
    request: str
    stamp: float | None
    source: str
    context: str
    answer: bool = True
    order: int = 0
    original: str = ""
    setting_target: str = ""

    @cached_property
    def requested_setting(self) -> SettingAssignment | None:
        if "설정" in self.request or "set " in self.request.casefold():
            return parse_setting_assignment(self.request)
        return None

    @cached_property
    def assigned(self) -> SettingAssignment | None:
        """A directive alone cannot establish that a setting took effect."""
        if not self.answer or not ("설정" in self.body or "set " in self.body.casefold()):
            return None
        requested = self.requested_setting
        if requested is None:
            return None
        # Focusing a preview can hide 'for this test only' or a later denial.
        return requested if confirmed_assignment(self.original or self.body, requested) else None

    @cached_property
    def rejected_setting(self) -> bool:
        return bool(self.answer and self.requested_setting and not self.assigned
                    and failed_assignment(self.original or self.body, self.requested_setting))


def _attribute(clause: str, terms: frozenset[str], *, replacement: bool) -> tuple[str, ...]:
    for match in _ATTRIBUTE.finditer(clause):
        if replacement and not _ASSIGNMENT.match(clause[match.end():]):
            continue
        words = tuple(_stem(token) for token in match[1].split())
        if terms.intersection(words) and len(set(words) - _FILLER) >= 2:
            return words
    return ()


def _topic_pairs(text: str, terms: frozenset[str]) -> set[tuple[str, str]]:
    words = [_stem(word) for word in _WORD.findall(text.casefold())]
    return {(a, b) for a, b in zip(words, words[1:]) if a != b and a in terms and b in terms}


_Related = Callable[[Observation, Observation], bool]


def superseded_settings(
    samples: list[Observation], query: str, related: _Related, *, keep_prior: bool,
) -> set[int]:
    """Compare confirmed assignments without treating adjacent devices as revisions."""
    reports = [(row, setting, task_terms(setting.subject + " " + setting.scope + " " + row.setting_target))
               for row in samples if (setting := row.requested_setting) and (row.assigned or row.rejected_setting)]
    if len(reports) < 2:
        return set()
    terms = task_terms(query)
    excluded = set()
    for old, prior, old_terms in reports:
        for new, change, new_terms in reports:
            if old is new or prior.unit != change.unit:
                continue
            if change.identity == prior.identity and old.setting_target == new.setting_target:
                # A rejected request is evidence about its own target, but
                # it cannot replace that target's last successful report.
                if keep_prior or not new.assigned:
                    continue
                if not old.rejected_setting and (
                    not change.supersedes(prior) or old.stamp is None or new.stamp is None or old.stamp >= new.stamp
                    or (old.source == new.source and old.order and new.order and old.order >= new.order)
                ):
                    continue
            else:
                # Only disambiguate sibling settings if the question names one.
                if (len(terms & old_terms & new_terms) < 2 or len(old_terms - new_terms) != 1
                        or len(new_terms - old_terms) != 1 or terms & (old_terms - new_terms)
                        or not terms & (new_terms - old_terms)):
                    continue
            if not related(old, new):
                continue
            excluded.add(old.index)
            # Never drop a later request to restore the previous value.
            excluded.update(
                row.index for row in samples if not row.answer and row.source == old.source
                and 0 < row.order == old.order - 1 and row.request == old.request
            )
            break
    return excluded


def _editions(text: str) -> set[str]:
    return {re.sub(r"\s+", "", match.casefold()) for match in _RELEASE.findall(text)}


def _owners(body: str, request: str) -> set[tuple[str, str]]:
    for text in (body, request):
        owners = {(name.casefold(), kind.casefold()) for name, kind in _SETTING_OWNER.findall(text)
                  if name not in _FILLER and not qualifiers(name)}
        if owners:
            return owners
    return set()


def _replacements(body: str) -> Iterable[tuple[str, str]]:
    """Only join an affirmative retraction and its immediately following rule."""
    if len(body) > 640 or not re.search("폐기|폐지|철회|취소|무효화", body):
        return
    for paragraph in re.split(r"\n\s*\n|(?=^#{1,6}\s)", body, flags=re.M):
        clauses = _CLAUSES.split(paragraph)
        for revoked, replacement in zip(clauses, clauses[1:]):
            if (_CANCELLED.search(revoked) and _ADOPTED.search(replacement)
                    and not _PENDING.search(revoked + " " + replacement)
                    and not _FUTURE.search(revoked + " " + replacement)):
                yield revoked, replacement


def _retracted_property(terms: frozenset[str], prior: str, revoked: str, replacement: str) -> bool:
    """Bind both sentences to the earlier property, never just the version or product."""
    # A setting can be withdrawn in prose and restated as a configuration
    # assignment. Require the precise old number, unit and setting name.
    before = _ASSIGNED_TIME.findall(prior)
    after = _ASSIGNED_TIME.findall(replacement)
    if before or after:
        if len(before) != 1 or len(after) != 1:
            return False
        name, value, unit = before[0]
        if (name != after[0][0] or value == after[0][1] or unit != after[0][2]
                or not supported_terms(terms, name)):
            return False
        alias = {"ms": "밀리초", "s": "초", "h": "시간"}[unit.casefold()]
        return bool(re.search(rf"(?<![\d.]){value}\s*(?:{unit}(?![a-z])|{alias})", revoked, re.I))

    common = supported_terms(terms, prior) & supported_terms(terms, revoked + " " + replacement)
    if len(common) < 2:
        return False
    shared = task_terms(prior) & task_terms(revoked)
    old_hosts, new_hosts = _ENDPOINT.findall(prior), _ENDPOINT.findall(replacement)
    if old_hosts or new_hosts:
        return bool(
            len(old_hosts) == len(new_hosts) == 1 and old_hosts[0][1] == new_hosts[0][1]
            and old_hosts != new_hosts and len(shared) >= 2 and shared & common
            and re.search(r"바인딩|인터페이스|주소|접속|리스닝|수신", revoked)
        )
    # A schema correction may use paraphrases. Require separate stable
    # identifiers in the retraction and the replacement, both in the old rule.
    identifiers = set(_SYMBOL.findall(prior))
    if identifiers & set(_SYMBOL.findall(revoked)) and identifiers & set(_SYMBOL.findall(replacement)):
        return len(identifiers & set(_SYMBOL.findall(revoked + " " + replacement))) >= 2
    subject = task_terms(re.sub(r"^(?:\d+년\s*)?(?:\d+월\s*)?\d+일(?:에|의)?\s+", "", revoked))
    subject -= _RULE_NOUNS | {"결정", "방침", "방안", "원칙", "합의"}
    return bool(len(subject) >= 3 and subject <= shared and len(subject & common) >= 2
                and supported_terms(common, replacement) and _RULE_VALUE.search(prior))


def retracted_decisions(
    rows: list[Observation], query: str, terms: frozenset[str], *, historical: bool, related: _Related,
) -> set[int]:
    """Retire only explicitly reversed decisions, in the same directory and scope."""
    if len(terms) < 2:
        return set()
    answers = [row for row in rows if row.answer and row.stamp is not None]
    changes = [(row, a, b) for row in answers for a, b in _replacements(row.body)]
    if not changes:
        return set()
    editions = _editions(query)
    if len(editions) > 1 or re.search(r"비교|전후|변경\s*전|수정\s*전|당시|그때|\b(?:compare|before)\b", query, re.I):
        return set()
    if historical:
        # A release question may end with an aside explaining the user's
        # memory of an earlier number. A second question is not an aside.
        first, _, tail = query.partition("?")
        if not editions or not _editions(first):
            return set()
        if not (
            (not re.search(r"처음|초기|최초|예전|이전|기존|과거|이력", first)
             and "?" not in tail and _EXPLANATION.search(tail))
            or ("월개정" in next(iter(editions)) and re.search(r"아직|여전히|현행|지금", first)
                and not re.search(r"처음|초기|최초|예전|이전|과거|이력", query))
        ):
            return set()
    excluded = set()
    for new, revoked, replacement in changes:
        if editions and editions != (_editions(replacement) or _editions(new.request)):
            continue
        combined = revoked + " " + replacement
        scope = _scope(combined, new.request)
        owners = _owners(combined, new.request)
        updated = {name for name, _, _ in _ASSIGNED_TIME.findall(replacement)}
        for old in answers:
            if (old.stamp >= new.stamp or old.index in excluded or len(old.body) > 640
                    or different_subjects(old.request, new.request)):
                continue
            if updated and any(name not in updated and supported_terms(terms, name)
                               for name, _, _ in _ASSIGNED_TIME.findall(old.body)):
                # This same hit supplies another requested setting. Suppressing
                # the whole turn would erase evidence the change did not touch.
                continue
            for prior in _CLAUSES.split(old.body):
                if (not prior or _PENDING.search(prior) or not _retracted_property(terms, prior, revoked, replacement)
                        or _scope(prior, old.request) != scope
                        or shift(prior, old.request) != shift(combined, new.request)
                        or different_subjects(prior, replacement) or not related(old, new)):
                    continue
                previous_owners = _owners(prior, old.request)
                if (owners or previous_owners) and owners != previous_owners:
                    continue
                excluded.add(old.index)
                break
    return excluded


def _reassigned(
    rows: list[Observation], terms: frozenset[str], assigned: dict, additions: list, related: _Related | None,
) -> set[int]:
    """Compare the named property itself when a question paraphrases its label.

    An additional recipient invalidates an exclusive statement only. A
    different topic in the following sentence cannot set this one's scope.
    """
    if not assigned and not additions:
        return set()
    removed = set()
    for row in rows:
        for clause in _CLAUSES.split(row.body):
            if assigned and (targets := assigned.get(_attribute(clause, terms, replacement=False))):
                if any(row.stamp < new.stamp and scope == _scope(clause, row.request)
                       and (related is None or related(row, new)) for new, scope in targets):
                    removed.add(row.index)
                    break
            if additions and _EXCLUSIVE.search(clause) and _DISPATCH.search(clause):
                topic = _topic_pairs(clause, terms)
                if any(row.stamp < new.stamp and topic & names and scope == _scope(clause, row.request)
                       and (related is None or related(row, new)) for new, scope, names in additions):
                    removed.add(row.index)
                    break
    return removed


# Reserved in the conversation index only. It admits an explicit statement
# of withdrawal or uncertainty, never a number derived from that statement.
STATUS_BIT = 1 << 48
# A permissive substring scan allows the regex engine to skip long runs of
# text without a possible initial. Only the query checks word boundaries.
_MAY_HAVE_STATUS = re.compile("|".join(p.pattern.replace(r"\b", "") for p in (_RETIRED, _UNKNOWN)))


def passage_mask(text: str) -> int:
    lower = text.casefold().replace("i\u0307", "i").replace("ı", "i")
    return measurement_mask(text) | (STATUS_BIT if _MAY_HAVE_STATUS.search(lower) else 0)


@dataclass(frozen=True)
class TaskEvidence:
    terms: frozenset[str]
    fields: tuple[re.Pattern[str], ...]
    price: bool
    reason: bool
    followup: bool
    schedule: bool
    recipients: frozenset[str]
    durations: tuple[re.Pattern[str], ...]
    topic: tuple[str, str] | None
    status_fields: frozenset[int]
    power_duration: str
    setting_labels: frozenset[tuple[str, str]]
    version: _VersionRequest | None = None

    @classmethod
    def parse(cls, query: str, subject: re.Pattern[str] | None) -> TaskEvidence:
        task = subject.sub(" ", query) if subject else query
        fields = tuple(answer for question, answer in _EXACT_FIELDS if question.search(task))
        if _WHO.search(task):
            fields += (_DELIVERY_TARGET if _DISPATCH.search(task) else _OWNER,)
        first = re.split("[?？]", task, maxsplit=1)[0]
        terms = task_terms(task) | response_codes(task) if _KOREAN.search(task) else frozenset()
        return cls(terms, fields,
                   bool(_MONEY_QUERY.search(task)), bool(_FEEDBACK.search(task)), bool(_FOLLOWUP.search(task)),
                   bool(_SCHEDULE.search(task)), frozenset(_RECIPIENT.findall(task)),
                   tuple(p for p in _DURATION_SUBJECTS if p.search(first)),
                   _topic(task) if len(terms) >= 3 else None,
                   _status_fields(first), _power_duration(first), _setting_labels(query),
                   _VersionRequest.parse(query))

    def conflicting_subject(self, text: str, request: str) -> bool:
        """Prefer an explicit answer subject, then the question it answered."""
        if self.setting_labels and ("설정" in request or "set " in request.casefold()):
            if setting := parse_setting_assignment(request):
                target = setting.subject + " " + setting.scope
                reported = parse_setting_assignment(text, allow_report=True)
                if reported:
                    target = reported.subject + " " + reported.scope
                labels = _setting_labels(target)
                for family, _ in labels:
                    choices = {pair for pair in self.setting_labels if pair[0] == family}
                    if choices and choices.isdisjoint(labels):
                        return True
        if not self.topic:
            return False
        modifier, noun = self.topic
        for source in (text, request):
            if noun in source and (pair := _topic(source)) and pair[1] == noun:
                return modifier != pair[0] and modifier not in source
        return False

    def supports_topic(self, text: str, request: str) -> bool:
        return len(supported_terms(self.terms, text + " " + request)) >= 2

    def explains_value(self, value: str, original: str) -> bool:
        """Use an adjacent definition of this reading only as a topic hint."""
        if not value or "\n" in value or not supported_terms(self.terms, value):
            return False
        before, found, following = original.partition(value)
        if not found or (before and not before.endswith((" ", "\n"))) or value in following:
            return False
        context = _VALUE_CONTEXT.match(following)
        if not context:
            return False
        line = context[1]
        return (not re.search(r"\d", line) and not qualifiers(line) and not _PENDING.search(line)
                and not _FUTURE.search(line) and self.supports_topic(value, line))

    def may_change(self, text: str, *, current: bool) -> bool:
        return bool(len(self.terms) >= 2 and (
            _changed(text) or (current and _OBSERVED.search(text)) or _RECIPIENT_ADDED.search(text)
        ))

    def applicable_now(self, text: str) -> str:
        if self.schedule or not _FUTURE.search(text):
            return text
        return "\n".join(
            line for line in _CLAUSES.split(text)
            if not (future := _FUTURE.search(line)) or _PRESENT.search(line, future.end())
        )

    def unavailable(self, text: str, measured: str, request: str = "") -> str:
        """Prefer the requested field over a sibling's numerical answer."""
        if len(self.terms) < 2 or not _UNKNOWN.search(text):
            return ""
        direct = supported_terms(self.terms, measured)
        for line in _CLAUSES.split(text):
            if (not _UNKNOWN.search(line) or line.rstrip().endswith(("?", "？"))
                    or _DENIES_UNKNOWN.search(line) or measurement_mask(line)):
                continue
            terms = supported_terms(self.terms, line)
            if len(terms) < 2:
                continue
            if self.status_fields and (fields := _status_fields(line)) and not fields & self.status_fields:
                continue
            if self.power_duration and (duration := _power_duration(line)) and self.power_duration != duration:
                continue
            if self.topic and self.topic[0] not in line:
                # A sibling can share the generic noun and metric. Its
                # missing result cannot replace a short, attributed value.
                if self.topic[0] not in request or _topic(line):
                    continue
            if (not measured and len(terms - {"측정", "기록", "시간", "결과", "기간", "여부"}) >= 2
                    and (not self.topic or terms - set(self.topic))):
                # An explicit lack of a reading can itself answer a
                # question. A generic unit is not evidence of the subject.
                return line
            if self.durations:
                if not any(p.search(line) for p in self.durations):
                    continue
                if any(p.search(measured) for p in self.durations):
                    continue
            elif not measured or len(terms) <= len(direct):
                continue
            return line
        return ""

    def version_evidence(self, text: str, request: str = "") -> str:
        """Keep only evidence of the requested version/build, if any."""
        return self.version.focus(text, request) if self.version else text

    def supported_field(self, text: str, request: str) -> bool:
        if self.version and not self.version_evidence(text, request):
            return False
        if self.price:
            for clause in _CLAUSES.split(text):
                if clause.rstrip().endswith(("?", "？")):
                    continue
                local = supported_terms(self.terms, clause)
                if self.terms and not local and not (
                    _MONEY_FIELD.search(request) and self.supports_topic("", request) and len(text) < 160
                ):
                    continue
                if _MONEY_VALUE.search(clause) or (
                    (_MONEY_FIELD.search(clause) or _MONEY_FIELD.search(request))
                    and (_PRICE_RATE.search(clause) or _UNKNOWN.search(clause))
                ):
                    return True
            return False
        return not self.fields or any(p.search(text) for p in self.fields) or bool(_UNKNOWN.search(text))

    def explains_incident(self, text: str) -> bool:
        """A concrete prior incident can explain a decision without 'because'."""
        return bool(self.reason and _PRIOR_INCIDENT.search(text) and any(
            _PRIOR_INCIDENT.search(line) and self.supports_topic(line, "") for line in _CLAUSES.split(text)
        ))

    def support(self, text: str, request: str) -> float:
        """Reward an explanation or next action beside a matching task."""
        if not (self.terms and (self.reason or self.followup)):
            return 0
        # A short answer to the same question can use pronouns or another
        # language. The two anchors must sit in its own request.
        linked = len(text) <= 360 and len(supported_terms(self.terms, request)) >= 2
        if linked and self.reason and _FEEDBACK.search(request) and supported_terms(self.terms, text):
            return 3
        for line in _CLAUSES.split(text):
            if (self.reason and len(text) <= 360 and _PRIOR_INCIDENT.search(line)
                    and supported_terms(self.terms, line) and self.supports_topic(text, "")):
                return 2
            if not ((self.reason and _RATIONALE.search(line)) or (self.followup and _PENDING_TASK.search(line))):
                continue
            terms = supported_terms(self.terms, line)
            if linked and self.reason and (_FEEDBACK.search(request) or _RATIONALE.search(line)):
                return 3
            if terms and (len(terms) >= 2 or (len(text) <= 360 and len(terms | supported_terms(self.terms, request)) >= 2)):
                return 2
        return 0

    def withdrawn_measurement(self, text: str) -> bool:
        if len(self.terms) < 2 or not _RETIRED.search(text) or not _UNKNOWN.search(text):
            return False
        active = [line for line in _CLAUSES.split(text) if _RETIRED.search(line) and _effective(line)]
        return bool(active and len(supported_terms(self.terms, " ".join(active))) >= 2
                    and not measurement_mask(text))

    def revoked_rules(self, rows: list[Observation], *, related: _Related) -> set[int]:
        """Bind an explicit retraction to an earlier rule in the same workspace."""
        if len(self.terms) < 2:
            return set()
        answers = [r for r in rows if r.answer and r.stamp is not None]
        revisions = [(r, subject) for r in answers if (subject := _revocation_topic(r)) is not None]
        if not revisions:
            return set()
        excluded = set()
        for new, subject in revisions:
            direct = supported_terms(self.terms, new.body)
            topics = direct | supported_terms(self.terms, new.request)
            if not direct or len(topics) < 2:
                continue
            scope = _scope(new.body, new.request)
            hours = shift(new.body, _SHIFT_EVENT.sub("", new.request))
            for old in answers:
                if old.stamp >= new.stamp or not _RULE_VALUE.search(old.body):
                    continue
                previous = supported_terms(self.terms, old.body)
                if not direct & previous or len(previous - topics) > 1:
                    continue
                if len(topics & (previous | supported_terms(self.terms, old.request))) < 2:
                    continue
                # A reply can discuss several policies. A named retraction
                # must identify the requested property or the earlier rule.
                if subject and subject - self.terms - task_terms(old.body) - task_terms(old.request):
                    continue
                if (_scope(old.body, old.request) != scope
                        or shift(old.body, _SHIFT_EVENT.sub("", old.request)) != hours
                        or different_subjects(old.body, new.body) or different_subjects(old.request, new.request)
                        or not related(old, new)):
                    continue
                excluded.add(old.index)
        return excluded

    def superseded(
        self, candidates: Iterable[Observation], *, current: bool, measured: bool, related: _Related | None = None,
        explicit_only: bool = False,
    ) -> set[int]:
        """Look for agreement inside a statement, never just across a report."""
        if len(self.terms) < 2:
            return set()
        rows = [row for row in candidates if row.stamp is not None]
        assigned: dict[tuple[str, ...], list[tuple[Observation, tuple]]] = {}
        additions = []
        changes: dict[tuple, list] = {}
        # The unit-aware pass compares actual readings in one pass. Only
        # look for explicit changes here when a unit has already been bound.
        inferred_reading = current and not (measured or explicit_only)
        for row in rows:
            if not row.answer or not self.may_change(row.body, current=inferred_reading):
                continue
            clauses = _CLAUSES.split(row.body)
            for i, clause in enumerate(clauses):
                if not self.schedule and _FUTURE.search(clause):
                    continue
                effective = _changed(clause)
                added = _RECIPIENT_ADDED.search(clause)
                reading = inferred_reading and _OBSERVED.search(clause) and not row.requested_setting
                if not (effective or added or reading) or _PENDING.search(clause):
                    continue
                if added:
                    pairs = _topic_pairs(clause[:added.start()], self.terms)
                    if pairs:
                        additions.append((row, _scope(clause, row.request), pairs))
                if not effective and not reading:
                    continue
                if effective and (key := _attribute(clause, self.terms, replacement=True)):
                    if current or measured or any(term.startswith(key[-1]) for term in self.terms):
                        assigned.setdefault(key, []).append((row, _scope(clause, row.request)))
                matched = supported_terms(self.terms, clause)
                if len(matched) < 2 and _ELLIPSIS.search(clause):
                    matched = supported_terms(self.terms, row.request)
                # A short declaration may introduce the replacement in
                # the next sentence. Require a repeated task noun.
                if matched and i + 1 < len(clauses) and (
                    not _PENDING.search(clauses[i + 1]) or (_RETIRED.search(clause) and _UNKNOWN.search(clauses[i + 1]))
                ):
                    detail = supported_terms(self.terms, clauses[i + 1])
                    if detail & matched:
                        matched |= detail
                if len(matched) >= 2:
                    changes.setdefault(_scope(clause, row.request), []).append((row, matched, effective, clause))
        excluded = _reassigned(rows, self.terms, assigned, additions, related)
        if not changes:
            return excluded
        for entries in changes.values():
            entries.sort(key=lambda item: item[0].stamp, reverse=True)
        for row in rows:
            matched = supported_terms(self.terms, row.body)
            if len(matched) < 2:
                matched |= supported_terms(self.terms, row.request)
            if len(matched) < 2:
                continue
            scope = _scope(row.body, row.request)
            for new, fields, effective, clause in changes.get(scope, ()):
                if row.stamp >= new.stamp:
                    break
                if not effective and row.requested_setting:
                    continue
                # Who receives the same notification is the changing
                # value, not a different subject. Require both alternatives
                # in the question and both send actions in the evidence.
                if (effective and current and len(self.recipients) >= 2
                        and matched & self.recipients and fields & self.recipients
                        and (matched & fields) - self.recipients
                        and _DISPATCH.search(clause) and _DISPATCH.search(row.body)
                        and len(task_terms(clause) & task_terms(row.body)) >= 2
                        and (related is None or related(row, new))):
                    excluded.add(row.index)
                    break
                if len(matched & fields) < 2:
                    continue
                if effective and matched <= fields and (related is None or related(row, new)):
                    excluded.add(row.index)
                    break
                if not current or len(matched - fields) > 1 or fields < matched:
                    continue
                # A new reading can omit a generic term in the question.
                # Match the two statements themselves before preferring it.
                names = task_terms(clause)
                if any(
                    len(task_terms(older) & names) >= 3
                    and (effective or (_OBSERVED.search(older) and _OBSERVED.search(clause)))
                    for older in _CLAUSES.split(row.body)
                ) and (related is None or related(row, new)):
                    excluded.add(row.index)
                    break
        return excluded
