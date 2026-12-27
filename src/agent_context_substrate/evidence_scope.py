"""Bind requested environments and units to individual statements before ranking."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
import re

from .retrieval_scoring import positive_query, query_timing, temporal_preference


# Interfaces and deployment tiers are independent. A production CLI can
# answer a CLI question but not a production desktop question.
_INTERFACE = {
    "cli": r"cli|command[ -]line|명령줄|커맨드라인",
    "desktop": r"desktop|데스크톱|데스크탑",
    "mobile": r"mobile|모바일",
    "kiosk": r"kiosk|키오스크",
    "web": r"web(?: app)?|browser|브라우저|웹(?:앱|에서|으로|을|은|과|에|의|(?=\s|$))",
}
# "운영" is also the ordinary word for running an activity. Require a
# deployment context before treating it as a tier qualifier.
_KO_OPERATING = r"(?<![가-힣])(?<!시범 )(?<!시험 )(?<!테스트 )운영"
_KO_DEPLOYMENT_NOUN = (
    r"(?:환경|서버|시스템|서비스|데이터(?:베이스)?|계정|인스턴스|클러스터|"
    r"배포|설정|타임아웃|제한\s*시간|값|버전|빌드|모드|(?:오류|에러)\s*코드|"
    r"지연(?:시간)?|응답(?:시간|속도|률)?|처리(?:시간|속도|량|율)|"
    r"재시도(?:횟수|간격|율)?|(?:성공|가동)률|(?:실패|오류)율|"
    r"기준(?:값|치)?|지표|로그(?:파일)?|웹사이트)"
    r"(?=$|[\W\d]|[은는이가을를의와과도에]|으?로|입니|였)"
)
_DEPLOYMENT_METRIC = (
    r"(?:p\d+|latency|response\s+time|throughput|timeouts?|logs?)(?![a-z0-9])|"
    r"몇\s*(?:ms(?![a-z0-9])|밀리초|초|%|퍼센트)"
)
_INTERFACE_LABEL = r"(?:" + "|".join(_INTERFACE.values()) + r")(?![a-z0-9])"
_KO_PRODUCTION = (
    _KO_OPERATING + r"(?:계(?:[은는이가을를]|에서|에)?(?![가-힣])|"
    r"(?:에서|에|으로)(?:는|도|만)?(?![가-힣])|"
    rf"(?=\s*(?:{_KO_DEPLOYMENT_NOUN}|{_INTERFACE_LABEL}|{_DEPLOYMENT_METRIC})))"
)
_TIER = {
    "production": (r"prod(?:uction)?|live(?=\s+(?:web|site|server|system|environment|checkout))|"
                   + _KO_PRODUCTION + r"|프로덕션|상용\s*환경"),
    "staging": r"staging|스테이징",
    "sandbox": r"sandbox|test (?:environment|server)|샌드박스|테스트\s*(?:환경|서버)",
    "training": r"training(?=\s+(?:web|site|server|system|environment|checkout))|교육\s*환경",
}
_AXES = tuple(map(frozenset, (_INTERFACE, _TIER)))
_QUALIFIER = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(f"(?P<{key}>{pattern})" for key, pattern in (_INTERFACE | _TIER).items())
    + r")(?![a-z0-9])", re.I,
)
_KO_TIER_LABEL = re.compile(rf"(?<![a-z0-9])(?P<production>{_KO_OPERATING})(?![a-z0-9])", re.I)
_TIER_JOIN = re.compile(r"\s*(?:과|와|및|이?랑|/|·|,|and|or|vs\.?|말고|제외하고|대비)\s*", re.I)
_KO_TIER_END = re.compile(
    r"[은는이가을를의도](?![가-힣])|\s*(?=$|[.;,:!?？/·]|\d|말고|제외하고|각각|둘|모두|중|비교|차이)"
)
# Start with a digit so the regular-expression engine can skip non-numeric
# spans before testing the left boundary (e.g. the 95 in p95 is not a value).
_NUMBER = r"\d(?<![A-Za-z0-9_.]\d)\d*(?:[.,]\d+)*"
# Counts in summaries often spell out a small cardinal. Keep the source
# spelling and require a countable unit so "one" alone is never a value.
_KOREAN_COUNTS = "한 두 세 네 다섯 여섯 일곱 여덟 아홉 열".split()
_ENGLISH_COUNTS = "zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
_KOREAN_CARDINAL = rf"(?<!\w)(?:{'|'.join(_KOREAN_COUNTS)})"
_CARDINAL = rf"(?:{_KOREAN_CARDINAL}(?=\s*[건개명턴])|\b(?:{_ENGLISH_COUNTS})(?=\s+[a-z]))"
_COUNT_VALUE = rf"(?:{_NUMBER}|{_CARDINAL})"
_NUMBER_OR_CARDINAL = rf"(?:{_NUMBER}|{_KOREAN_CARDINAL}|\b(?:{_ENGLISH_COUNTS})(?=\s))"
# Configuration fields can carry the unit themselves. Keep the field
# name in the enclosing statement for both relevance and revision checks.
_MS_ASSIGNMENT = r"""(?<![a-z0-9])ms["']?\s*[:=]\s*["']?\d+(?:\.\d+)?(?![\w.,]?\d|[a-z_])"""
_SECONDS = r"(?:초(?!과|기|점|안|보|등|당)|s(?:ec(?:onds?)?)?(?![a-z0-9_]))"
_KOREAN_MINUTES = (
    r"분(?!기|량|야|석|할|(?:이|은|께서)?\s*(?:오[셨실]|왔|계[셨십신]|참석|참가|참여|신청|지원|방문))"
)
_MINUTES = rf"(?:{_KOREAN_MINUTES}|min(?:ute)?s?(?![a-z0-9_]))"
_HOURS = r"(?:시간(?!대|표|외|당)|h(?:ours?|rs?)?(?![a-z0-9_]))"
_DAYS_VALUE = r"(?:일(?!자|정|치|월|에|부|반|차)|days?(?![a-z0-9_]))"
_KOREAN_WEEKS = (
    r"주(?=$|[\W\d]|(?:일|간|째|동안|처럼|만큼|만|씩|부터|까지|에서|으?로|에|"
    r"[은는이가을를의와과도]|입니|였|야|죠|쯤|고(?=[\s,.!?]))(?![a-z]))"
)
_WEEKS = rf"(?:{_KOREAN_WEEKS}|weeks?(?![a-z0-9_]))"
_PERIOD = "|".join((_SECONDS, _DAYS_VALUE, _WEEKS, _HOURS, _MINUTES))
_GENERAL_PERIOD = (
    r"시간[을이은]?\s*얼마나|(?:만료|유효|대기|교체)\s*(?:기간|간격|시간).{0,12}얼마|"
    r"\b(?:expiry|expiration|retention|validity|waiting|grace|retry) (?:period|interval|duration|delay|time)\b"
)
_PHYSICAL_LENGTHS = (
    (r"mm|millimet(?:er|re)s?|밀리미터|㎜", "m밀㎜"),
    (r"cm|centimet(?:er|re)s?|센티미터|㎝", "c센㎝"),
    (r"km|kilomet(?:er|re)s?|킬로미터|㎞", "k킬㎞"),
    (r"m|met(?:er|re)s?|미터", "m미"),
)
_RECORD_COUNT_VALUE = (
    _COUNT_VALUE + r"\s*(?:건(?!물|강|설|의사|조|너)|"
    r"(?:cases?|events?|requests?|messages?|rows?|records?|tickets?|entries|errors?|"
    r"imported|exported|processed|rejected|accepted|skipped|failed|succeeded)\b)"
)
_COUNT_QUALIFIER = r"(?:(?:actual|final|confirmed|observed|recorded|planned|scheduled|expected)\s+)?"
_KOREAN_LINE_COUNT = (
    r"(?:줄|행)(?=$|[\W\d]|입니|이(?:었|야|지|냐|다)|인(?:가|지)|일까|였|으?로|[은는이가을를도만씩](?![가-힣]))"
)
_LINE_COUNT_VALUE = rf"{_NUMBER_OR_CARDINAL}\s*(?:{_KOREAN_LINE_COUNT}|(?:rows?|lines?)\b)"
_PERCENT_VALUE = _NUMBER + r"\s*(?:%|퍼센트|percent\b)"
_RESPONSE_RATE = re.compile(r"\b(?:failure|error|success|retry) rate\b|비율|발생률|오류율|실패율|성공률", re.I)
# Query expression, value expression, possible initials in a value (see measurement_mask).
_MEASUREMENTS = (
    (r"몇\s*(?:달러|USD)|how many dollars|\bin (?:USD|dollars)\b",
     r"(?:\$|\bUSD)\s*\d|" + _NUMBER + r"\s*(?:달러|USD|dollars?\b)", "$u달d"),
    (r"몇\s*(?:ms|밀리초)|how many milliseconds|\bin (?:ms|milliseconds)\b",
     _NUMBER + r"\s*(?:ms(?![a-z])|밀리초|milliseconds?\b)|" + _MS_ASSIGNMENT, "m밀"),
    (r"몇\s*초|how many seconds|\bin seconds\b",
     _NUMBER_OR_CARDINAL + r"\s*" + _SECONDS, "s초"),
    (r"몇\s*(?:건|개|회|명)\s*중\s*몇|how many .{0,40}out of how many",
     r"\d(?<![\d/]\d)\d*\s*(?:건|개|회|명)?\s*(?:중|/|out of)\s*\d+(?![\d/])", "건개회명중/o"),
    (r"몇\s*(?:%|퍼센트)|what percentage", _PERCENT_VALUE, "%퍼p"),
    (r"\bin events (?:per second|/s)\b|초당\s*몇\s*건", r"\d\s*(?:events?\s*(?:/s|per second)|건/초)|초당\s*\d+\s*건", "e건"),
    (r"몇\s*명(?!령|칭|세)|how many (?:actual |real )?(?:people|users|participants|reviewers|volunteers)\b",
     _COUNT_VALUE + r"\s*(?:명(?!령|칭|세|단|함)|(?:(?:active|assigned|registered|unique|real|actual|test)\s+)?"
     r"(?:people|persons?|users?|participants?|reviewers?|members?|volunteers?|operators?|visitors?|attendees?)\b)", "명arutpmov"),
    (r"몇\s*턴|how many turns\b", _COUNT_VALUE + r"\s*(?:턴|turns?\b)", "턴t"),
    (rf"몇\s*건|how many {_COUNT_QUALIFIER}(?:cases|events|records|rows|requests|errors|tickets|entries|messages)\b",
     _RECORD_COUNT_VALUE, "건cermtipasf"),
    (r"몇\s*개(?:였|야|입|인|나|로|가|지|[?？]|$)", _COUNT_VALUE + r"\s*개(?!월|발|선|인정보|념|요)", "개"),
    (r"몇\s*(?:MB|메가바이트)|\bin (?:MB|megabytes)\b", _NUMBER + r"\s*(?:MB(?![a-z])|메가바이트|megabytes?\b)", "m메"),
    (r"몇\s*(?:GB|기가바이트)|\bin (?:GB|gigabytes)\b", _NUMBER + r"\s*(?:GB(?![a-z])|기가바이트|gigabytes?\b)", "g기"),
    (r"몇\s*시(?!간)|\b(?:what|which) time (?:did|does|do|is|was|will|should)\b",
     r"(?<!\d)(?:[01]?\d|2[0-3])(?:\s*시(?!간)|:[0-5]\d(?!\d)|\s*[ap]\.?m\.?\b)", "시:ap"),
    (r"(?:어느|몇\s*번째|어떤)\s*행(?!동|사)|\b(?:which|what) row\b",
     r"(?:\brow\s*(?:no\.?|#)?\s*\d+\b|\d+\s*(?:번(?:째)?\s*)?행(?!동|사))", "r행번"),
    (r"(?:저장\s*공간|용량|파일\s*크기).{0,12}얼마|how much (?:disk )?(?:space|storage)",
     _NUMBER + r"\s*(?:[kmgt]i?b(?![a-z])|(?:kilo|mega|giga|tera)?bytes?\b|(?:킬로|메가|기가|테라)?바이트)", "kmgtb킬메기가테바"),
    (rf"몇\s*{_KOREAN_MINUTES}|how many minutes|\bin minutes\b",
     _NUMBER_OR_CARDINAL + r"\s*" + _MINUTES, "분m"),
    (r"몇\s*시간(?!대|표|외|당)|how many hours|\bin hours\b", _NUMBER_OR_CARDINAL + r"\s*" + _HOURS, "시h"),
    (r"몇\s*(?:개의?\s*)?(?:버전|세대)(?!부터|에서|까지|으?로(?:\s|$))|\bhow many (?:versions|generations|revisions)\b",
     _NUMBER + r"\s*(?:개의?\s*)?(?:버전|세대(?!주)|(?:versions?|generations?|revisions?)\b)", "개버세vgr"),
    (r"(?:몇\s*|\bin\s+)(?:dB|데시벨)|(?:dB|데시벨)(?:로|로는)?.{0,28}얼마",
     _NUMBER + r"\s*(?:dB(?:[AC])?(?![a-z])|데시벨)", "d데"),
    (_GENERAL_PERIOD, _NUMBER_OR_CARDINAL + r"\s*(?:" + _PERIOD + ")", "초s일d주w시h분m"),
    (r"(?:며칠|몇\s*일)(?!자|에|날|이야|인지|부터|까지)\s*(?:이나|정도|간|동안|씩|더|로|가|유효|보관|유지|저장|남|쓸|걸|걸리|지나)|"
     r"(?:기간|만료|기한|유지|대기|보존|보관|잠금|소요).{0,20}(?:며칠|몇\s*일)|\b(?:how many|in) days\b",
     _NUMBER_OR_CARDINAL + r"\s*" + _DAYS_VALUE, "일d"),
    (rf"몇\s*{_KOREAN_WEEKS}|\b(?:how many|in) weeks\b",
     _NUMBER_OR_CARDINAL + r"\s*" + _WEEKS, "주w"),
    *(
        (rf"(?:몇\s*|\b(?:in|how many)\s+)(?:{forms})(?![a-z0-9_²³^])",
         rf"{_NUMBER}\s*(?:{forms})(?![a-z0-9_²³^])", initials)
        for forms, initials in _PHYSICAL_LENGTHS
    ),
    (rf"몇\s*{_KOREAN_LINE_COUNT}|\bhow many {_COUNT_QUALIFIER}lines\b", _LINE_COUNT_VALUE, "줄행rl"),
)
_UNITS = tuple((re.compile(q, re.I), re.compile(v, re.I)) for q, v, _ in _MEASUREMENTS)
_PERCENT = next(value for _, value in _UNITS if value.pattern == _PERCENT_VALUE)
_BROAD_PERIOD = next(value for query, value in _UNITS if query.pattern == _GENERAL_PERIOD)
_DAYS = next(value for _, value in _UNITS if value.pattern == _NUMBER_OR_CARDINAL + r"\s*" + _DAYS_VALUE)
_OUTCOME_COUNT_UNITS = frozenset(value for _, value in _UNITS
                                 if value.pattern in {_RECORD_COUNT_VALUE, _LINE_COUNT_VALUE})
_CALENDAR_DATE = re.compile(r"(?:날짜|일자|예정일|마감일|예정된\s*날|몇\s*월)\s*(?:[이가은는을를]|로)?\s*(?:며칠|몇\s*일)")
# Bit assignments and value expressions are part of the derived conversation
# index format. Bump its schema version when changing them.
_UNIT_BITS = {value: 1 << i for i, (_, value) in enumerate(_UNITS)}
# Only run full expressions for plausible suffixes. Prefix currency/row
# labels have dedicated alternatives, even when no unit follows the number.
# Multiple units can share a prefix (a count may also start a ratio).
# Only the end of a Korean count matters here. The unit expression below
# checks the whole original token, including all boundaries and exclusions.
_COUNT_ENDINGS = "".join(word[-1] for word in _KOREAN_COUNTS)
_POSSIBLE_VALUE = re.compile(
    rf"(?:\d|[{_COUNT_ENDINGS}]|{_ENGLISH_COUNTS})(?=\s*([^\W\d_]|[%/:㎜㎝㎞]))"
    r"|\$|usd(?=\s*\d)|row(?=\s*(?:no\.?|#)?\s*\d)"
    r"""|ms(?=["']?\s*[:=])"""
)
_BY_INITIAL: dict[str, list[tuple[re.Pattern[str], int]]] = {}
for (_, _, _initials), _rule in zip(_MEASUREMENTS, _UNIT_BITS.items(), strict=True):
    for _initial in set(_initials):
        _BY_INITIAL.setdefault(_initial, []).append(_rule)


def measurement_mask(text: str) -> int:
    """Lack of a unit can rule a passage out. Presence alone never proves a match."""
    mask = checked = 0
    # One case-folded scan rather than a case-insensitive alternation for
    # every character. Python re.I also accepts dotted and dotless I.
    probe = text.casefold().replace("i\u0307", "i").replace("ı", "i")
    for match in _POSSIBLE_VALUE.finditer(probe):
        initial = match[1] or match[0][0]
        for value, bit in _BY_INITIAL.get(initial, ()):
            if not checked & bit:
                checked |= bit
                if value.search(text):
                    mask |= bit
    return mask


_PERCENTILE = re.compile(r"(?<![a-z0-9])p(\d{1,3})(?!\d)|(\d{1,3})\s*(?:백분위|(?:th|st|nd|rd) percentile)", re.I)
_P_LABEL = re.compile(
    r"(?<![a-z0-9])P\d{1,3}(?![a-z0-9])(?=\s*(?:목차|쪽|페이지|항목|표지|문서|등급|티켓|이슈|"
    r"(?i:page|bookmark|section|document|ticket|issue|priority)\b))"
)
_DISTRIBUTION = re.compile(
    r"지연|성능|분포|백분위|응답\s*시간|처리\s*시간|\b(?:latency|distribution|percentiles?|response time)\b", re.I,
)
_CLAUSE = re.compile(r"[;\n]+|(?<=[!?])|\.(?=\s|$)| (?=(?:Request|Then|Outcome): )")
_LINKED = re.compile(
    r",?\s+(?:and|while|whereas|but|versus|vs\.?|반면|하지만|그리고)\s+|"
    r"(?:이고|이며|였고|였으며|이지만|지만|인데)[, ]+|,\s+(?!\d)", re.I,
)
_HEADING = re.compile(r"^(?:#{1,6}\s+(.{1,120})|(.{1,70}):)$")
_GOAL = re.compile(
    r"\b(?:goals?|target(?:ed|s)?|proposed|planned|forecast|estimate[ds]?|budget)\b|목표|추정치|예상치|예산", re.I,
)
_COUNTS_OBSERVATION = re.compile(
    r"실제|실측|최종|확정(?:된)?\s*(?:수치|건수)|"
    r"몇\s*(?:건|줄|행)(?:이었|였|이나\s*나왔)|"
    r"\b(?:actual(?:ly)?|final|observed|recorded|measured|confirmed|logged)\b",
    re.I,
)
_AGREED_PLAN = r"기로\s*(?:했|함|합의|정했|결정)"
_COUNTS_INTENT = re.compile(
    rf"목표|계획|예정|{_AGREED_PLAN}|설정값|정원|할당량|한도|"
    r"(?:아야|어야|해야)\s*(?:하|해|할|했|돼|됩)|"
    r"\b(?:goal|plan(?:ned)?|scheduled|quota|limit|configured|should|must|need to)\b", re.I,
)
_NON_OBSERVED_COUNT = re.compile(
    r"(?:이어서\s*할|다음|후속|해야\s*할)\s*(?:일|작업|단계)(?:은|는|:).{1,180}"
    r"(?:[가-힣]+는\s*(?:일|것)입니다|할\s*(?:예정|계획))|"
    rf"{_AGREED_PLAN}|(?:예정|계획)(?:입니다|이다|이었|량|값|치|은|는|:)|"
    r"(?:건|줄|행)(?:으?로)\s*(?:세(?:어|는|도록)|간주(?:합니다|한다|하여)|취급(?:합니다|한다|해서))|"
    r"(?:설정값|정원|할당량|처리\s*한도)(?:은|는|:)|"
    r"[가-힣]면\s*(?:됩니다|돼요|충분합니다)|"
    r"(?:(?:성공|실패|완료|실행|종료|시작|입력|저장|전송)(?:하|되)|끝나)면(?=\s|[,，])|"
    r"\b(?:plan(?:s|ned)? to|(?:next step is|scheduled) to|"
    r"(?:quota|limit|batch size) (?:is|was) set to)\b",
    re.I,
)
_SHARED_VALUE = re.compile(r"\b(?:both|each)\b|둘\s*다|모두|각각", re.I)
_NOW = re.compile(r"\b(?:now|currently|current|updated to)\b|현재|지금|변경\s*후", re.I)
_GUESS = re.compile(
    r"[?？]\s*$|^(?:Request|Then): |^Capture the main facts,|"
    r"^(?:is|are|was|were|could|would|did|does)\s|(?:인가요|맞나요|이었지|였지)\s*$|"
    r"\b(?:if|unless|(?:would|might|could|will) be|"
    r"(?:not|never) (?:actually |yet )?(?:measured|observed|tested|recorded|confirmed|verified)|"
    r"(?:not|(?:hasn|haven|hadn)['’]t|never) been (?:measured|observed|recorded|confirmed|verified)|"
    r"(?:is|are|was|were|remains?) (?:unconfirmed|unverified|unmeasured))\b|"
    r"(?:이면|한다면|된다면|통과하면|미측정|측정된\s*(?:게|것이)\s*아)|"
    r"미(?:확인|검증|확정|기록)(?=\s*(?:입니다|이었|상태|[,.!?？]|$))|"
    r"(?:실측|측정|확인|검증|확정|기록)(?:하지|되지)\s*(?:않|못)", re.I,
)
_NO_MEASUREMENT = re.compile(
    r"\b(?:not (?:yet )?(?:measured|tested|verified)|no (?:measurement|reading|sample)s?|unmeasured)\b|"
    r"미측정|검증되지\s*않|측정하지\s*않|측정값.{0,8}없", re.I,
)
_NAME = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Za-z0-9_-]+")
_MULTIPLE = re.compile(
    r"비교|차이|각각|목록|모두|전부|함께|내역|변화|"
    r"\b(?:compare|versus|both|list|all|each|differences?|changes?|history|timeline)\b", re.I,
)
_EXCLUDE = re.compile(r"\b(?:not|instead of|excluding)\s+(?:the\s+)?$", re.I)
_EXCLUDE_KO = re.compile(r"\s*(?:말고|제외하고)\s*")
_POSSIBLE_EXCLUSION = re.compile(r"말고|제외하고|\b(?:not|instead|excluding)\b", re.I)
_COUNT = re.compile(r"(?<![\d.])(\d+)\s*(?:회|차례|번(?!째)|건|턴|times\b|runs?\b|events?\b)", re.I)
_RATIO_TOTAL = re.compile(r"(?<![\d./])\d+\s*/\s*(\d+)(?![\d/])")
_COMMON = frozenset(
    "how what which who where when was were did does do is are in the tell show find give compare current "
    "latest please for at on ms usd gb mb mm cm km this that it actual measured confirmed original initial goal target "
    "can could has have why should would will list after before record now check confirm measure we i they first "
    "entrance start end opening closing total results there".split()
)
_MEASURED_SUBJECT = re.compile(
    r"^(?:(?:현재|지금|최신|최근)\s+)?((?:[가-힣a-z0-9_-]{2,}\s+){1,5}?[가-힣]{2,})(?:은|는)\s+"
)
_CONTEXT_WORDS = frozenset("현재 지금 최근 최신 실제 최종 실측 이전 초기 당시 기존 기본 변경 수정 정정 평균".split())
_COMPOUND = re.compile(r"(?:고|며|지만|는데)[,\s]+|\b(?:and|while|also)\b|[?？]", re.I)
_CHANNELS = re.compile(r"(?<![\d.])(\d+)[ -]?(?:channels?\b|채널)", re.I)
_FLOOR = re.compile(r"(?<!\d)(\d+)\s*(?:층|(?:st|nd|rd|th)\s+floor\b)", re.I)
_RESPONSE_PREFIX = re.compile(
    r"(?:\b(?:http(?:/\d+(?:\.\d+)?)?|status|error|response)(?:\s+code)?|"
    r"(?:오류|에러|응답|상태)(?:\s*코드)?)\s*[:=#]?\s*$", re.I,
)
_RESPONSE_SUFFIX = re.compile(r"\s*(?:비율|발생률|오류|에러|응답|(?:rate|errors?|responses?|status)\b)", re.I)
_RESPONSE_CODE = re.compile(
    r"(?<![A-Za-z0-9_.-])([1-5]\d{2})(?![A-Za-z0-9_-]|\.\d|"
    r"\s*(?:건|개|줄|행|명|대|장|회|번|초|밀리초|분|시간|일|퍼센트|%|"
    r"(?:ms|s|[kmgt]i?b|users?|requests?|times?|seconds?|minutes?|events?|rows?)\b))", re.I,
)
# A labelled device or position is not a trial count ("3번 중", "3번 실행").
_ORDINAL = re.compile(
    r"(?<![\d.])(\d+)\s*(호(?!출|환|스트)|번(?!째|역|이나|씩|까지|을|의|만|\s*(?:중|연속|반복|실행|시도|재시도|측정|테스트|실패|성공|확인)))"
)
_NUMBERED_UNIT = re.compile(
    r"(?<![a-z0-9])(?:unit|device|machine|node|rack|room|station|pump|bay|slot|chamber|camera|sensor)"
    r"(?:[ _-]?#?)0*(\d{1,4})(?![a-z0-9]|\.\d)", re.I,
)
_NAMED_UNIT = re.compile(
    r"\b(unit|device|machine|node|rack|room|station|pump|bay|slot|chamber|camera|sensor|line|site|region)"
    r"[ _-](alpha|beta|gamma|delta|east|west|north|south|[a-z]\d{0,3})(?![a-z0-9])", re.I,
)
_LOCATION = re.compile(
    r"(?<!\w)[A-Z](?:홀|동|관|층|실|구역|라인|공장|호기)"
    r"(?=[^\w]|$|에서는|에서도|에서|으로|에는|부터|까지|[은는이가을를와과의에로도만](?![가-힣]))"
)


def lettered_locations(text: str) -> tuple[str, ...]:
    """Preserve a site label that would become two one-character tokens."""
    return tuple(dict.fromkeys(word.casefold() for word in _LOCATION.findall(text)))


_CONTINUATION = re.compile(
    r"^(?:(?:that|this|the same)\s+(?:row|record|entry|item|case)\b|(?:해당|그|이)\s*(?:행|항목|사례))", re.I,
)


def _qualifier_matches(text: str) -> list[re.Match[str]]:
    matches = list(_QUALIFIER.finditer(text))
    if "운영" not in text:
        return matches
    peers = [match for match in matches if match.lastgroup in _TIER and match.lastgroup != "production"]
    if not peers:
        return matches
    used = {match.start() for match in matches if match.lastgroup == "production"}
    # An adjacent named tier identifies a bare deployment label. Keep its
    # own span so exclusions and comparisons still operate on both sides.
    for label in _KO_TIER_LABEL.finditer(text):
        if label.start() in used:
            continue
        if any(
            (label.end() <= peer.start() and _TIER_JOIN.fullmatch(text, label.end(), peer.start()))
            or (
                peer.end() <= label.start() and _TIER_JOIN.fullmatch(text, peer.end(), label.start())
                and _KO_TIER_END.match(text, label.end())
            )
            for peer in peers
        ):
            matches.append(label)
    return sorted(matches, key=lambda match: match.start())


def qualifiers(text: str) -> frozenset[str]:
    return frozenset(match.lastgroup for match in _qualifier_matches(text))


def measurement_label(text: str) -> tuple[str, ...]:
    """Extract the subject of a named reading, excluding time and environment."""
    match = _MEASURED_SUBJECT.match(text[:180].casefold())
    if not match:
        return ()
    return tuple(word for word in match[1].split() if word not in _CONTEXT_WORDS and not qualifiers(word))


def matches_measurement_label(label: tuple[str, ...], answer: str, request: str) -> bool:
    """A short value can inherit its subject from the exact question it answered.

    Two otherwise identical labels with different equipment names identify
    different readings. A longer version of the same label is compatible.
    """
    if len(label) < 3:
        return True
    for evidence in (answer, request):
        other = measurement_label(evidence)
        if len(other) >= 3 and other[-2:] == label[-2:]:
            common = min(len(label), len(other))
            return other[-common:] == label[-common:]
    return True


def response_codes(text: str) -> frozenset[str]:
    """Distinguish a named HTTP response from a count, duration or percentage."""
    return frozenset(
        match[1] for match in _RESPONSE_CODE.finditer(text)
        if _RESPONSE_PREFIX.search(text, max(0, match.start() - 36), match.start())
        or _RESPONSE_SUFFIX.match(text, match.end())
    )


def _ordinals(text: str) -> frozenset[str]:
    if not text:
        return frozenset()
    return frozenset(number + suffix for number, suffix in _ORDINAL.findall(text)) | frozenset(
        number + "번" for number in _NUMBERED_UNIT.findall(text)
    ) | frozenset(f"{noun.lower()}-{label.lower()}" for noun, label in _NAMED_UNIT.findall(text))


def target_query(text: str) -> str:
    """Remove only a rejected alternative, preserving any preceding project name."""
    if not _POSSIBLE_EXCLUSION.search(text):
        return positive_query(text.strip())
    matches = _qualifier_matches(text)
    mentioned = {match.lastgroup for match in matches}
    for match in reversed(matches):
        if not any(match.lastgroup in axis and len(axis & mentioned) > 1 for axis in _AXES):
            continue
        before = _EXCLUDE.search(text[:match.start()])
        after = _EXCLUDE_KO.match(text, match.end())
        if before:
            text = text[:before.start()] + text[match.end():]
        elif after:
            text = text[:match.start()] + text[after.end():]
    # A rejected topic in a later sentence must not become a positive
    # search term. Retain the project and identifiers in earlier sentences.
    text = re.sub(r"(?<=[.!?？])\s+\S+\s+(?:말고|제외하고)[,\s]+(?=\S{2,}\s+\S+)", " ", text)
    return positive_query(text.strip())


def _percentiles(text: str) -> frozenset[str]:
    return frozenset(left or right for left, right in _PERCENTILE.findall(text))


def _names(text: str) -> frozenset[str]:
    return frozenset(
        name.casefold() for name in _NAME.findall(text)
        if name.casefold() not in _COMMON and not _QUALIFIER.fullmatch(name) and not _PERCENTILE.fullmatch(name)
    )


def _inherit(primary: frozenset[str], fallback: frozenset[str]) -> frozenset[str]:
    """A stated interface overrides an inherited interface, not the deployment tier."""
    if not primary or not fallback:
        return primary or fallback
    return primary.union(*(axis & fallback for axis in _AXES if not primary & axis))


def _statements(text: str):
    """Keep a section label attached until the next heading, not the next number."""
    heading = ""
    for line in text.splitlines():
        match = _HEADING.fullmatch(line.strip())
        if match:
            heading = match[1] or match[2]
            continue
        for part in _CLAUSE.split(line):
            part = part.strip()
            if part:
                yield heading, part


@dataclass(frozen=True)
class EvidenceScope:
    requested: frozenset[str]
    percentiles: frozenset[str]
    unit: re.Pattern[str] | None
    names: frozenset[str]
    historical: bool
    earliest: bool
    current: bool
    asks_goal: bool
    single_question: bool
    counts: frozenset[str]
    alternatives: tuple[re.Pattern[str], ...] = ()
    channels: frozenset[str] = frozenset()
    floors: frozenset[str] = frozenset()
    ordinals: frozenset[str] = frozenset()
    quoted_measurement: bool = False
    asks_observed_count: bool = False
    codes: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, query: str) -> EvidenceScope:
        return cls.with_preference(query)[0]

    @classmethod
    def with_preference(cls, query: str) -> tuple[EvidenceScope, int]:
        """Share time parsing across scope and ranking without caching private queries."""
        text = target_query(query)
        historical, preference = query_timing(text)
        matches = [
            (match.start(), value) for question, value in _UNITS if (match := question.search(text))
            and not (value is _DAYS and _CALENDAR_DATE.search(text))
        ]
        if len(matches) > 1:
            # An explicit unit wins over a general duration cue in the same
            # question ("retention period in weeks").
            matches = [
                (start, value) for start, value in matches
                if value is not _BROAD_PERIOD or all(
                    other is value or _COMPOUND.search(text, min(start, pos), max(start, pos))
                    for pos, other in matches
                )
            ]
        codes = response_codes(text) if matches or _RESPONSE_RATE.search(text) else frozenset()
        if not matches and codes and _RESPONSE_RATE.search(text):
            matches.append((0, _PERCENT))
        unit = matches[0][1] if matches else None
        # Require an independent question on either side of a conjunction.
        # Nested units ("events per second", "out of how many") still bind
        # to a single measurement and cannot match a standalone count.
        alternatives = tuple(
            value for start, value in matches[1:]
            if _COMPOUND.search(text, min(start, matches[0][0]), max(start, matches[0][0]))
        )
        # A document or issue label such as P1 is not necessarily a
        # percentile. Keep the statistics filter for actual measurements.
        percentile_text = text if unit or _DISTRIBUTION.search(text) else _P_LABEL.sub(" ", text)
        scope = cls(
            qualifiers(text), _percentiles(percentile_text), unit, _names(text), historical,
            bool(re.search(r"\b(?:original(?:ly)?|initial(?:ly)?|earliest)\b|처음|최초|초기(?!화)", text, re.I)
                 and not _MULTIPLE.search(text)),
            preference > 0, bool(_GOAL.search(text)),
            text.count("?") == 1 and not alternatives and not _MULTIPLE.search(text),
            frozenset(_COUNT.findall(text)), alternatives, frozenset(_CHANNELS.findall(text)),
            frozenset(_FLOOR.findall(text)), _ordinals(text),
            quoted_measurement=bool(unit and unit.search(text)),
            asks_observed_count=bool(_COUNTS_OBSERVATION.search(text) and not _COUNTS_INTENT.search(text)),
            codes=codes,
        )
        return scope, preference if text == query else temporal_preference(query)

    @property
    def comparing(self) -> bool:
        return any(len(axis & self.requested) > 1 for axis in _AXES)

    @property
    def quantitative(self) -> bool:
        return bool(self.unit or self.percentiles)

    @property
    def observed_count(self) -> bool:
        return self.asks_observed_count and self.unit in _OUTCOME_COUNT_UNITS

    @property
    def unit_bit(self) -> int:
        return _UNIT_BITS.get(self.unit, 0) | sum(_UNIT_BITS[value] for value in self.alternatives)

    def explicit_coordinate(self, statement: str) -> bool:
        return bool((self.floors and self.floors == frozenset(_FLOOR.findall(statement)))
                    or (self.codes and self.codes == frozenset(_RESPONSE_CODE.findall(statement))))

    def count_match(self, text: str) -> bool:
        # Denominators can identify the size of a trial, never its outcome.
        return bool(self.counts and (
            self.counts.intersection(_COUNT.findall(text)) or self.counts.intersection(_RATIO_TOTAL.findall(text))
        ))

    def preview_title(self, title: str, snippet: str) -> str:
        # Preserve the question verbatim in the opened source, but do not
        # reintroduce its proposed value above a different measured answer.
        if self.quantitative and _GUESS.search(title) and any(value.search(title) for _, value in _UNITS):
            return snippet[:80]
        return title

    @cached_property
    def _qualifiers(self) -> Callable[[str], frozenset[str]]:
        # A request can accompany many passages. The same sentence is
        # checked again after splitting and during revision selection. Bound
        # the entries to this scope so no input survives in a global cache.
        return lru_cache(maxsize=128)(qualifiers)

    def _compatible(self, actual: frozenset[str], *, strict: bool, shared: bool = False) -> bool:
        for axis in _AXES:
            wanted = self.requested & axis
            present = actual & axis
            if wanted and (present or strict) and not (wanted & present):
                return False
            if strict and not shared and wanted and present - wanted:
                return False  # ambiguous attribution within one statement
        return True

    def _parts(self, sentence: str) -> list[str]:
        """Separate contrasting measurements, retaining literal excerpts."""
        if not self.quantitative or not _LINKED.search(sentence):
            return [sentence]
        labels = self._qualifiers(sentence)
        multiple = (
            len(_percentiles(sentence)) > 1 or any(len(labels & axis) > 1 for axis in _AXES)
            or (self.ordinals and len(_ordinals(sentence)) > 1)
            or (self.channels and len(set(_CHANNELS.findall(sentence))) > 1)
            or (self.floors and len(set(_FLOOR.findall(sentence))) > 1)
            or (self.codes and len(set(_RESPONSE_CODE.findall(sentence))) > 1)
        )
        unit = self.unit or next((value for _, value in _UNITS if value.search(sentence)), None)
        values = list(unit.finditer(sentence)) if unit else []
        if len(values) < 2 and not multiple:
            return [sentence]
        if not multiple and len(values) == 2 and len(_names(sentence)) <= 1:
            # A coordinated update can state the subject once. Mark the
            # omission; never silently splice the old value into a new one.
            now = _NOW.search(sentence, values[0].end(), values[1].start())
            if now and self.current:
                return [sentence[:values[0].start()].rstrip() + " … " + sentence[now.start():]]
            if now and self.earliest:
                return [sentence[:values[0].end()]]
            if now:
                return [sentence]
            if not _GOAL.search(sentence) and re.fullmatch(
                r"\s*(?:and|및|와|과|하고)\s*", sentence[values[0].end():values[1].start()], re.I,
            ):
                return [sentence]
        return _LINKED.split(sentence)

    def literal_parts(self, sentence: str, request: str, source: str) -> Iterable[str]:
        """For dates and error codes, bind each clause to its own environment."""
        if not self.requested:
            yield sentence
            return
        context = _inherit(qualifiers(source), qualifiers(request))
        for part in _LINKED.split(sentence):
            if self._compatible(_inherit(qualifiers(part), context), strict=True):
                yield part.strip()

    def focus(self, text: str, *, request: str = "", topic: str = "") -> str:
        """Keep an answer's own evidence. Never take a value from its question."""
        if self.channels and not self.channels.intersection(_CHANNELS.findall(text) + _CHANNELS.findall(request)):
            return ""
        if self.alternatives:
            return "\n".join(dict.fromkeys(
                line for unit in (self.unit, *self.alternatives)
                for line in replace(self, unit=unit, alternatives=()).focus(
                    text, request=request, topic=topic,
                ).splitlines()
            ))
        if not (self.requested or self.quantitative or self.floors or self.channels or self.ordinals or self.codes):
            return text
        # Reject impossible passages cheaply before splitting every line.
        if self.unit and not self.unit.search(text):
            return ""
        if self.ordinals and all(
            name.endswith(("번", "호")) and name[:-1] not in text and name[:-1] not in request
            for name in self.ordinals
        ):
            return ""
        inherited = self._qualifiers(request) if self.requested else frozenset()
        requested_positions = _ordinals(request) if self.ordinals else frozenset()
        # A stand-alone percentage cannot borrow the question's code
        # when the reply explicitly reports a different response.
        codes_in_context = (_RESPONSE_CODE.findall(text) or _RESPONSE_CODE.findall(request)) if self.codes else ()
        if self.quantitative:
            if self.percentiles and not self.percentiles.intersection(_percentiles(text) | _percentiles(request)):
                return ""
            if self.requested:
                available = self._qualifiers(text) | inherited
                if any(wanted and not (wanted & available) for wanted in (self.requested & axis for axis in _AXES)):
                    return ""
        elif self.requested:
            actual = self._qualifiers(text)
            if any(wanted and not wanted & (actual | inherited) for wanted in (self.requested & axis for axis in _AXES)):
                return ""
            if not self._compatible(_inherit(actual, inherited), strict=False):
                return ""
            if not (self.floors or self.channels or self.ordinals or self.codes or (actual - self.requested)):
                return text
        kept = []
        linked = False
        observed_count = self.observed_count
        for heading, sentence in _statements(text):
            # A row number is often immediately followed by the explanation
            # of the failure. Only attach an explicit, non-numeric reference.
            if linked and _CONTINUATION.search(sentence) and not _GUESS.search(sentence) and not re.search(r"\d", sentence):
                if not qualifiers(sentence) and not _GOAL.search(sentence):
                    kept[-1] += ". " + sentence
            linked = False
            if self.unit and not self.unit.search(sentence):
                continue
            if self.quantitative and sentence.endswith(("?", "？")):
                continue
            # Do not combine a percentile or platform on one side of a
            # conjunction with a value on the other.
            context = _inherit(self._qualifiers(heading), inherited) if self.requested and heading else inherited
            shared = bool(
                self.quantitative and _SHARED_VALUE.search(sentence)
                and self.unit and len(self.unit.findall(sentence)) == 1
                and not _GOAL.search(sentence) and not _GUESS.search(sentence)
            )
            parts = [sentence] if shared else self._parts(sentence)
            for part in parts:
                if self.unit and part is not sentence and not self.unit.search(part):
                    continue
                if self.quantitative and _GUESS.search(part):
                    continue
                if self.quantitative and not self.asks_goal and _GOAL.search(f"{heading} {part}"):
                    continue
                if observed_count and _NON_OBSERVED_COUNT.search(part):
                    continue
                if self.floors:
                    floors = set(_FLOOR.findall(part) or _FLOOR.findall(heading) or _FLOOR.findall(request))
                    if not self.floors.intersection(floors) or (not shared and floors - self.floors):
                        continue
                if self.channels:
                    channels = set(_CHANNELS.findall(part) or _CHANNELS.findall(heading) or _CHANNELS.findall(request))
                    if not self.channels.intersection(channels) or (not shared and channels - self.channels):
                        continue
                if self.ordinals:
                    numbers = _ordinals(part) or _ordinals(heading) or requested_positions
                    if not self.ordinals.intersection(numbers) or (not shared and numbers - self.ordinals):
                        continue
                if self.codes:
                    codes = set(_RESPONSE_CODE.findall(part) or _RESPONSE_CODE.findall(heading) or codes_in_context)
                    if not codes or not codes <= self.codes:
                        continue
                if self.percentiles:
                    percentiles = _percentiles(part) or _percentiles(heading) or _percentiles(request)
                    if not percentiles & self.percentiles or (not shared and percentiles - self.percentiles):
                        continue
                if self.quantitative and self.names:
                    words = re.findall(r"[a-z0-9_-]+", f"{heading} {part}".casefold())
                    if not self.names.intersection(words):
                        if _NO_MEASUREMENT.search(text):
                            continue
                        # An abbreviated response can rely on its question or
                        # a coordinated subject, but not over a contrary name.
                        # A topic by itself cannot turn a number from an
                        # unrelated answer into evidence for a single metric.
                        supplied = (_names(sentence) if len(parts) > 1 else frozenset()) or _names(request)
                        if topic:
                            supplied = supplied | _names(topic)
                        if not self.names.intersection(supplied):
                            continue
                        # A new subject in the statement overrides the title.
                        # In a short metric report the first capitalized word
                        # can also be a common noun repeated in the request.
                        other = _names(part) - self.names
                        if other and not other.issubset(set(re.findall(r"[a-z0-9_-]+", request.casefold()))):
                            continue
                if self.requested and not self._compatible(
                    _inherit(self._qualifiers(part), context), strict=self.quantitative, shared=shared,
                ):
                    continue
                kept.append(f"{heading} — {part}" if heading else part)
                linked = bool(self.unit and re.search(r"\brow\s*\d+|\d+\s*행", part, re.I))
        if self.current and self.quantitative and not self.comparing and len(kept) > 1:
            current = [line for line in kept if _NOW.search(line)]
            if current and len({qualifiers(line) for line in kept}) == 1:
                kept = current
        return "\n".join(kept)

    def older_samples(
        self, terms: Iterable[str], samples: Iterable[tuple[int, str, str, float | None]],
        *, missing: frozenset[int] = frozenset(),
    ) -> set[int]:
        """For current values, compare only measurements of the same subject and scope.

        Ties and records without a source time are not proof of supersession.
        A cross-environment comparison needs a separate latest sample per side.
        """
        if self.historical or self.alternatives or not (self.unit or self.percentiles):
            return set()
        anchors = [
            term for term in terms
            if not temporal_preference(term) and not _QUALIFIER.fullmatch(term)
            and not _PERCENTILE.fullmatch(term) and term not in _COMMON
        ]
        dated = {}
        latest = {}
        status_by_label = {}
        latest_by_label = {}
        contexts = {}
        for index, text, request, stamp in samples:
            if stamp is None:
                continue
            unit = self.unit or next((pattern for _, pattern in _UNITS if pattern.search(text)), None)
            if not unit or (index not in missing and not unit.search(text)):
                continue
            # Use full, scoped statements before display clipping. A single
            # answer comparing multiple scopes is not an indivisible sample.
            if "\n" in text:
                continue
            body = text.casefold()
            context = request.casefold()
            matched = frozenset(term for term in anchors if term in body or term in context)
            if not matched:
                continue
            # A recalled number in a question is not a distinct metric.
            # A repeated explicit noun phrase is stronger evidence about
            # which quantity was measured than the wording of the prompt.
            if self.current and self.quoted_measurement and (label := _MEASURED_SUBJECT.match(body)):
                direct = frozenset(t for t in matched if not t.isdigit() and t in body)
                if sum(t in label[1] for t in direct) >= 2:
                    matched = direct | {label[1]}
            if request not in contexts:
                contexts[request] = (
                    self._qualifiers(request), _ordinals(request), frozenset(_FLOOR.findall(request)),
                    frozenset(_CHANNELS.findall(request)), _percentiles(request),
                )
            inherited, ordinal, floor, channel, percentile = contexts[request]
            environment = _inherit(self._qualifiers(body), inherited)
            names = _names(text) or self.names
            positions = (
                _ordinals(body) or ordinal,
                frozenset(_FLOOR.findall(body)) or floor,
                frozenset(_CHANNELS.findall(body)) or channel,
            )
            codes = response_codes(body) or response_codes(context)
            series = (environment, _percentiles(body) or percentile, unit.pattern, names, positions, codes)
            if missing and (label := _MEASURED_SUBJECT.match(body)) and len(matched) >= 2:
                # Only an identical named reading can move between unavailable
                # and measured. Neither a shared unit nor a shared title suffices.
                identity = (series, " ".join(label[1].split()))
                status_by_label[index] = (identity, stamp)
                latest_by_label[identity] = max(stamp, latest_by_label.get(identity, stamp))
            if index in missing:
                continue
            dated[index] = (series, matched, stamp)
            key = (series, matched)
            latest[key] = max(stamp, latest.get(key, stamp))
        affected = {identity for index, (identity, _) in status_by_label.items() if index in missing}
        older = {index for index, (identity, stamp) in status_by_label.items()
                 if identity in affected and stamp < latest_by_label[identity]}
        for index, (series, matched, stamp) in dated.items():
            if stamp < latest[series, matched]:
                older.add(index)
            elif self.names and self.percentiles and len(matched) >= 3:
                # A later answer may abbreviate a named metric. Require
                # the same unit, subject, environment and percentile.
                if any(latest.get((series, matched - {term}), stamp) > stamp for term in matched):
                    older.add(index)
        return older
