"""Local evidence for mixed-language software questions in a named workspace."""

from __future__ import annotations

from dataclasses import dataclass
import re


# These are shared concepts in the question and the answer, not strings
# appended to the full-text query. Match identifier parts as well as prose.
_TOPICS = tuple(re.compile(pattern, re.I) for pattern in (
    r"폴더|디렉터리|디렉토리|\b(?:folder|director(?:y|ies)|workspace)s?\b",
    r"경로|위치|\b(?:paths?|location|root)\b",
    r"선택기|\b(?:picker|chooser|dialog)\b",
    r"옮기|옮겼|옮긴|이동|\b(?:mov(?:e[ds]?|ing)|relocat\w*)\b",
    r"재현|\breproduc\w*\b",
    r"워크북|통합\s*문서|스프레드시트|\b(?:workbooks?|spreadsheets?)\b",
    r"워크시트|시트|(?<![가-힣])탭(?:을|이|은|에|의|\s|$)|\b(?:worksheets?|sheets?|tabs?)\b",
    r"확대|축소|줌(?:을|이|은|\s|$)|\bzoom\w*\b",
    r"대조|비교|\b(?:comparisons?|compar(?:e[ds]?|ing))\b",
    r"감시|워처|알림|\b(?:watch(?:ers?|ing)?|notifications?|file events?)\b",
    r"저장|\b(?:sav(?:e[ds]?|ing)|stor(?:e[ds]?|ing))\b",
    r"공유|네트워크|\b(?:network|share[ds]?|unc)\b",
    r"임시|\b(?:temp(?:orary)?|tmp)\b",
    r"문서|\bdocuments?\b",
    r"설치|\binstall\w*\b",
    r"빌드|\bbuilds?\b",
    r"배포|출시|릴리스|\b(?:deploy\w*|release[ds]?|rollout)\b",
    r"테스트|회귀|\b(?:tests?|testing|spec|regression|automated case|assert\w*)\b",
    r"실행|돌리|돌린|\b(?:runs?|ran|rerun|execut\w*)\b",
    r"스냅샷|스크린샷|캡처|\b(?:snapshots?|screenshots?|golden)\b",
    r"폰트|서체|글꼴|\b(?:fonts?|typeface|glyph\w*)\b",
    r"별칭|\balias(?:es)?\b",
    r"폴백|대체|\bfallback\b",
    r"갱신|새로\s*고침|\b(?:refresh\w*|renew\w*|heartbeat)\b",
    r"임대|\bleases?\b",
    r"토큰|\btokens?\b",
    r"연결|접속|\b(?:reconnect\w*|connectivity|connect\w*|online)\b",
    r"오프라인|연결\s*끊|\b(?:offline|disconnected|airplane mode)\b",
    r"태블릿|\btablet\w*\b",
    r"양식|폼|\bforms?\b",
    r"작업자|조작|수동|\b(?:operator|manually|manual|user action)\b",
    r"서명|\b(?:signature|signed|unsigned|sign-off)\b",
    r"가로\s*(?:화면|모드)|\blandscape\b",
    r"사이트|현장|센터|\b(?:site|field|location|region)s?\b",
    r"시간대|현지\s*시간|\b(?:time[ -]?zone|local time|tz|utc)\b",
    r"이벤트|\bevents?\b",
    r"수신|\breceiv(?:ed|es?|ing|ers?)\b",
    r"이메일|전자우편|메일|\b(?:e-?mails?|mail(?:ing|ed)?)\b",
    r"전송|송신|발송|\b(?:send(?:s|er|ing)?|sent|transmit\w*|deliver\w*)\b",
    r"중복|재전송|두\s*번|두\s*배|\b(?:twice|duplicat\w*|repeat\w*|double[ds]?|resent|replay\w*)\b",
    r"경보|경고|알람|\b(?:alarms?|alerts?|warnings?)\b",
    r"표시|화면|모니터|디스플레이|\b(?:display\w*|screens?|visib\w*|monitors?)\b",
    r"(?<![가-힣])(?:행|줄)(?:이|을|은|의|에|\s|$)|\brows?\b",
    r"빈칸|빈\s*(?:값|구간)|\b(?:null|missing|empty|gap)\b",
    r"재생|\breplay\w*\b",
    r"패치|수정|\b(?:fix(?:e[ds])?|patch(?:e[ds])?)\b",
    r"장비|기기|\b(?:devices?|hardware)\b",
    r"호환|\bcompatib\w*\b",
    r"소스|코드|\b(?:source|code)\b",
    r"구성|설정|\b(?:settings?|config\w*|options?)\b",
    r"백업|\bback[ -]?up\w*\b",
    r"복구|\b(?:recover\w*|restore\w*)\b",
    r"로그|기록|\b(?:logs?|logged|recorded)\b",
    r"캐시|\bcach\w*\b",
    r"로그인|인증|\b(?:login|sign in|auth\w*)\b",
))
# A localized title can be shared across languages. The reply must
# independently support the requested property.
_FORM = re.compile(r"신청(?:서|표)|접수(?:증|표)|양식|용지|\b(?:slips?|forms?)\b", re.I)
_BLANK = re.compile(r"미작성|작성\s*전|빈\s*(?:용지|양식|신청)|\b(?:blank|empty|unfilled|unused)\b", re.I)
_FILLED = re.compile(
    r"작성한|작성\s*후|기입한|마친|작성\s*완료|\b(?:completed|filled|used|signed)\b", re.I,
)
_TALLY = re.compile(r"집계|인원|합산|계산|\b(?:tally|tallies|tallied|counts?|totals?|subtract\w*)\b", re.I)
_REGISTRATION = re.compile(
    r"신청(?!표|서)|수강\s*등록|예약|\b(?:registrations?|sign[- ]?ups?|booking\w*|reservations?|enrol\w*)\b", re.I,
)
_CAPACITY = re.compile(
    r"좌석|정원|수용\s*인원|빈자리|\b(?:seats?|capacity|vacanc\w*|spots?)\b", re.I,
)
_OFFICE_TOPICS = tuple(re.compile(pattern, re.I) for pattern in (
    r"교정(?:용|본|지)?|시안|\b(?:proofs?|proofread\w*|drafts?)\b",
    r"표식|라벨|워터마크|꼬리표|\b(?:labels?|watermarks?|tags?)\b",
    r"문서|소책자|책자|매뉴얼|\b(?:booklets?|documents?|manuals?)\b",
    r"페이지|쪽수|첫\s*장|\bpages?\b",
    r"봉투|우편물|\b(?:envelopes?|packages?|mailings?)\b",
    r"전달|인도|배송|\b(?:deliver\w*|hand[ -]?off\w*)\b",
    r"출입구|입구|\bentrances?\b",
    r"창구|데스크|접수대|\b(?:desks?|counter)\b",
    r"도서관|\blibrar(?:y|ies)\b",
    r"게시판|표지판|간판|안내판|\b(?:signs?|signboards?|signage|notices?)\b",
    r"복도|통로|\b(?:corridors?|hallways?|passageways?)\b",
    r"조명|전구|(?:복도|작업|천장|실내)\s*등|\b(?:lights?|lighting|lamps?|bulbs?)\b",
    r"센서|감지기|\b(?:sensors?|detectors?)\b",
    r"보고서|리포트|\breports?\b",
)) + (_FORM, _BLANK, _FILLED, _TALLY, _REGISTRATION, _CAPACITY)
_ASKED_OBJECT = re.compile(
    r"\b(?:which|what|where (?:is|are|was|were|do|does|did))\s+(?:the\s+)?"
    r"((?:[a-z-]+\s+){0,3}([a-z-]+))(?=\s+(?:is|are|does|did|do|should|can|go|was|were|would)\b)",
    re.I,
)
_RISK_QUERY = re.compile(
    r"\b(?:what (?:could|can|might) go wrong|what (?:risk|problem)|what to watch out for)\b", re.I,
)
_RISK_ANSWER = re.compile(
    r"경우|\b[가-힣]{2,}면\b|문제|위험|방지|주의|오류|실패|대비|"
    r"\b(?:risk|issue|error|unless|if|otherwise|check for|prevent\w*)\b", re.I,
)
_CODE_QUERY = re.compile(
    r"함수|메서드|클래스|엔트리|중단점|\b(?:function|method|class|breakpoint|entry point)\b", re.I,
)
_SYMBOL = re.compile(r"(?:\x60|^|\s)(?:[A-Za-z]\w*_[a-z]\w*|[a-z]+[A-Z]\w+)(?=\x60|\(|\s|$)")
_INCIDENT_QUERY = re.compile(
    r"(?:오류|에러|예외|이벤트|로그|경고|알람)\s*(?:명|이름|코드|기호)|어떤\s*(?:로그|기호)|"
    r"\b(?:error|exception|event|log|alarm|warning)\s+(?:name|code|id|symbol)\b", re.I,
)
_INCIDENT_SYMBOL = re.compile(
    r"(?<![\w.])(?:[A-Z][a-z]+(?:[A-Z][a-zA-Z0-9]+)+|[A-Z][A-Z0-9]+(?:[_-][A-Z0-9]+)+)"
    r"(?![a-zA-Z0-9_]|\.\w)",
)
_ASKS_SYMBOL = re.compile(r"(?:어떤|무슨)\s*기호|(?:오류|경고|이벤트|예외)\s*(?:명|기호|이름)")
_ASKS_PLACE = re.compile(r"어디|어느\s*(?:위치|곳)|보관\s*장소")
_SENTENCES = re.compile(r"[!?\n;]+|(?<=\.)\s+")
_INCIDENT = re.compile(
    r"\b(?:errors?|alert|warning|fault|exception|alarm|raised|rejected|triggered|failed|blocked|"
    r"expired|timed out|denied|stuck|invalid|cancelled|canceled)\b|경고|오류|예외|실패|거절|취소|만료|차단", re.I,
)
_NOT_INCIDENT = re.compile(
    r"\b(?:module|function|class name|example|not an? |not the |no (?:error|warning|incident))\b|"
    r"모듈|함수|예시|오류가\s*아니|경고가\s*아니", re.I,
)
_LOCATION = re.compile(
    r"\b(?:in|into|on|beside|by|at|to|inside|under|from|behind)\s+[^.?!;\n]{0,64}"
    r"\b(?:box|shelf|shelves|desk|cabinet|drawer|basket|rack|office|file|folder|envelope|counter|"
    r"tray|reception|locker|closet|bin|cupboard|safe|table|room|storage|station)\b|"
    r"(?:서랍|선반|책상|캐비닛|로비|접수대|사무실|보관함|상자|바구니|데스크|파일철|서가|창구|창고|금고)"
    r"(?:[가-힣\d ]{0,16})(?:에|로|안|위|옆|밑|뒤|앞|쪽|입니다)", re.I,
)
_FORM_KINDS = tuple(re.compile(kind, re.I) for kind in (
    r"비용|청구|교통비|정산|\b(?:expense|reimbursement|travel)\b",
    r"환불|반환|\brefund\b",
    r"신청|등록|접수|\b(?:registration|application|enrollment|sign-up|walk-up)\b",
    r"휴가|연차|\b(?:vacation|leave request)\b",
))


def _incident_report(text: str) -> bool:
    sentences = _SENTENCES.split(text)
    for i, sentence in enumerate(sentences):
        if not _INCIDENT_SYMBOL.search(sentence) or _NOT_INCIDENT.search(sentence):
            continue
        if _INCIDENT.search(sentence):
            return True
        # An observation followed by its explanation can span two sentences.
        if (i + 1 < len(sentences) and re.search(r"\b(?:saw|reported|logged|observed)\b|표시됐|기록됐", sentence, re.I)
                and _INCIDENT.search(sentences[i + 1]) and not _NOT_INCIDENT.search(sentences[i + 1])):
            return True
    return False


def structured_answer(query: str) -> re.Pattern[str] | None:
    """Specific requested objects in a Korean question with no Latin name.

    Do not infer the product or translate a proper noun. Require an
    independently checkable answer shape before consulting title hints.
    """
    if _ASKS_SYMBOL.search(query):
        return _INCIDENT_SYMBOL
    if _ASKS_PLACE.search(query) and _FORM.search(query) and (_BLANK.search(query) or _FILLED.search(query)):
        return _FORM
    return None


_SOURCE_FILE = re.compile(r"\b[\w.-]+\.(?:[cm]?[jt]sx?|py|rs|java|go|cs|c|cc|cpp|hpp|kt|rb|php|swift|sh|sql)\b", re.I)
_TEST_QUERY = re.compile(r"(?:단위|회귀|ci)\s*테스트|테스트\s*(?:이름|명)|\b(?:unit test|test name|regression test)\b", re.I)
_TEST_ARTIFACT = re.compile(r"\btests?[/_]|[._-](?:test|spec)[._-]|[Tt]est[A-Z]|_test\b")
_TIME_QUERY = re.compile(r"시각|몇\s*시|\b(?:when|timestamp|time of day)\b", re.I)
_CLOCK = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3])(?::[0-5]\d|시\s*\d+분)")
_JOB_QUERY = re.compile(
    r"(?:작업|실행|빌드|워커|작업자)\s*(?:ID|번호)|\b(?:build|run|job|worker) (?:id|number)\b", re.I,
)
_JOB = re.compile(r"\b[a-z]\w*(?:[-.][\w]+)*[-_]\d+\b|\b(?:build|run|job)\s*#?\d+", re.I)
_STAMP_QUERY = re.compile(r"시각|타임스탬프|\btimestamp\b", re.I)
_STAMP = re.compile(r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d|\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:Z|UTC|GMT|KST)\b", re.I)
_DELTA_QUERY = re.compile(r"전후|전.{2,75}후|\bbefore\b.{1,90}\bafter\b", re.I)
_DELTA = re.compile(r"이전.{2,160}이후|전에는.{2,160}후|\bbefore\b.{1,160}\bafter\b", re.I | re.S)
_REASON_QUERY = re.compile(r"이유|왜|\b(?:why|reason)\b", re.I)
_RATIONALE = re.compile(
    r"때문|방지|피하|대신|\b(?:if|otherwise|because|instead|whereas|avoids?|prevent\w*|so that)\b", re.I,
)
_STATUS_QUERY = re.compile(
    r"결과|판정|측정|얼마|걸린\s*시간|검증|확인했|\b(?:measured|tested|verified|verdict|result|how long)\b", re.I,
)
_NOT_CHECKED = re.compile(
    r"미측정|미검증|(?:결과|기록|측정값).{0,12}없|확인하지\s*않|"
    r"\b(?:no\b.{0,55}\b(?:result|measurement|verdict|evidence|data)|"
    r"(?:not|never)\s+(?:yet )?(?:tested|verified|measured|checked|run|ran))\b", re.I,
)
_FOLLOW_UP = re.compile(
    r"남은|남아|남았|이어[서갈받]|다음|미완료|교대|어디부터|"
    r"\b(?:still needs?|outstanding|pending|remaining|what remains|leave open|left open|resume)\b", re.I,
)
_ACTION = re.compile(
    r"남은|남아|미완료|미확인|다음은|해야|필요|먼저\s*(?:보|확인)|"
    r"\b(?:still (?:open|needs?)|(?:last|open) item|remaining|next step)\b", re.I,
)
_FEATURES = (
    (_CODE_QUERY, _SOURCE_FILE), (_CODE_QUERY, _SYMBOL), (_TEST_QUERY, _TEST_ARTIFACT),
    (_INCIDENT_QUERY, _INCIDENT_SYMBOL),
    (_TIME_QUERY, _CLOCK), (_DELTA_QUERY, _DELTA), (_REASON_QUERY, _RATIONALE),
    (_FOLLOW_UP, _ACTION), (_STATUS_QUERY, _NOT_CHECKED), (_JOB_QUERY, _JOB), (_STAMP_QUERY, _STAMP),
)
_CROSS_REGION = re.compile(r"리전\s*(?:간|사이)|\b(?:cross[- ]region|inter[- ]region|two regions|multi[- ]region)\b", re.I)
_ARCH = re.compile(r"(?<![a-z0-9_])(?:arm64|aarch64|x86[-_]64|amd64|x64)(?![a-z0-9_])", re.I)
_ARCHES = (re.compile(r"(?<![a-z0-9_])(?:arm64|aarch64)(?![a-z0-9_])", re.I),
           re.compile(r"(?<![a-z0-9_])(?:x86[-_]64|amd64|x64)(?![a-z0-9_])", re.I))
_DIRECTIONS = tuple((re.compile(a, re.I), re.compile(b, re.I)) for a, b in (
    (r"업로드|올리기|\bupload\w*\b", r"다운로드|내려받|\bdownload\w*\b"),
    (r"내보내|내보낸|\bexport\w*\b", r"가져오|가져온|\bimport\w*\b"),
    (r"로그인|\b(?:log[ -]?in|sign[ -]?in)\b", r"로그아웃|\b(?:log[ -]?out|sign[ -]?out)\b"),
))
_VERSIONED = re.compile(r"(?<![\w.])(?:debian|ubuntu|windows|android|python|macos)\s+\d+(?:\.\d+)*", re.I)
_NUMBERED = re.compile(r"(?<![a-z0-9_-])([a-z][a-z0-9_-]*[-_])(\d+)(?![a-z0-9_-])", re.I)
_PROPER = r"[A-Z][a-zA-Z0-9_-]{2,}(?:[ \t]+[A-Z][a-zA-Z0-9_-]+){0,3}"
_ACTOR = re.compile(
    rf"^\s*(?:(?:(?:This is )?[Ff]or |In )({_PROPER})(?=[,:]\s)|"
    rf"(?:The )?({_PROPER})(?: (?:service|app|project|system))?"
    r"(?= (?:uses|has|supports|stores|keeps|runs|requires|is configured|sets|saves|ships)\b|(?:의|은|는|에서는|에서)\s))",
)
_GENERIC_ACTORS = frozenset(
    "The This That One She They Who What Each Both Nobody Everyone Someone Windows Ubuntu Linux Android Python "
    "Result Status Note Before After "
    "Answer Warning Error Fix Decision Update Example Context Evidence Reason Cause Test Change".split()
)
_PLATFORM_ROLE = re.compile(
    r"(?:Linux|Windows|macOS|Ubuntu|Debian|Android|iOS|x86_64|AMD64|ARM64)\s+(?:CI|QA|VM|Runner|Builder|Job)"
)
_CLAIM = re.compile(r"[;\n]+|\.(?=\s|$)|,?\s+(?:and|but|while|whereas|반면|그리고)\s+|,\s+", re.I)
_REPLACEMENT = re.compile(
    r"\b(?:replaced|removed|superseded|retired|discontinued)\b|폐기했|철회했|대체했|삭제했", re.I,
)
_NEW_BEHAVIOUR = re.compile(r"\b(?:now|instead|no longer)\b|이제|지금은|변경\s*후|대신", re.I)
_UNCONFIRMED = re.compile(
    r"\b(?:if|may|might|will|could|should|planned|not (?:yet )?(?:been )?(?:replaced|removed))\b|"
    r"예정|계획|검토|제안|않았|[?？]", re.I,
)


@dataclass(frozen=True)
class ProjectQuestion:
    topics: tuple[re.Pattern[str], ...]
    features: tuple[re.Pattern[str], ...]
    restrictions: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...]
    workspace: str
    contrary: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...]
    requested_objects: tuple[re.Pattern[str], ...] = ()
    asks_risk: bool = False
    structured: re.Pattern[str] | None = None
    form_kinds: tuple[re.Pattern[str], ...] = ()

    @classmethod
    def parse(cls, query: str, workspace: str, *, localized: bool = False) -> ProjectQuestion:
        limits = []
        if _CROSS_REGION.search(query):
            limits.append((_CROSS_REGION, _CROSS_REGION))
        arches = [p for p in _ARCHES if p.search(query)]
        if arches:
            limits.append((_ARCH, arches[0] if len(arches) == 1 else _ARCH))
        versions = _VERSIONED.findall(query)
        if versions:
            required = re.compile(r"(?<![\w.])(?:" + "|".join(map(re.escape, versions)) + r")(?!\d|\.\d)", re.I)
            limits.append((_VERSIONED, required))
        numbered = {}
        for match in _NUMBERED.finditer(query):
            numbered.setdefault(match[1].casefold(), []).append(match[2])
        for prefix, digits in numbered.items():
            before, after = r"(?<![a-z0-9_-])" + re.escape(prefix), r"(?![a-z0-9_-])"
            limits.append((re.compile(before + r"\d+" + after, re.I),
                           re.compile(before + "(?:" + "|".join(digits) + ")" + after, re.I)))
        contrary = tuple((yes, no) for pair in _DIRECTIONS for yes, no in (pair, pair[::-1])
                         if yes.search(query) and not no.search(query))
        structured = structured_answer(query) if localized and not re.search(r"[A-Za-z]", query) else None
        topics = _TOPICS + _OFFICE_TOPICS if localized else _TOPICS
        if localized:
            # The same word "form" cannot supply two independent concepts.
            topics = tuple(p for p in topics if p is _FORM or not p.fullmatch("form"))
        requested = ()
        if localized:
            # The head of "which delivery form should ...?" distinguishes
            # an answer from other records about a delivery to the same place.
            nouns = [m[2] for m in _ASKED_OBJECT.finditer(query)]
            requested = tuple(p for p in topics if any(p.fullmatch(noun) for noun in nouns))
        kinds = tuple(p for p in _FORM_KINDS if p.search(query)) if structured is _FORM else ()
        return cls(tuple(p for p in topics if p.search(query)),
                   tuple(value for question, value in _FEATURES if question.search(query)), tuple(limits),
                   workspace, contrary, requested, localized and bool(_RISK_QUERY.search(query)), structured, kinds)

    def focus(self, text: str, request: str, *, full_name: str = "") -> str:
        # An explicit contrary attribution takes precedence over the cwd.
        actor = _ACTOR.match(text)
        # A platform plus an execution role names the environment. It
        # cannot turn this workspace into a different product or override
        # an explicitly different product named in the request.
        if actor and _PLATFORM_ROLE.fullmatch(actor[1] or actor[2]):
            actor = None
        actor = actor or _ACTOR.match(request)
        if actor:
            noun = actor[1] or actor[2]
            if (noun not in _GENERIC_ACTORS and not noun.isupper() and not _PLATFORM_ROLE.fullmatch(noun)
                    and noun.casefold() != self.workspace.casefold()
                    and not (full_name and re.sub(r"[ _-]+", "-", full_name.casefold())
                             == re.sub(r"[ _-]+", "-", noun.casefold()))):
                return ""
        if any(no.search(text) and not yes.search(text) for yes, no in self.contrary):
            return ""
        if self.structured is _FORM:
            # Keep the state, purpose and location on the same statement.
            # A nearby delivery address cannot qualify a signature rule.
            states = [p for p in (_BLANK, _FILLED) if p in self.topics]
            text = "\n".join(
                line for line in _SENTENCES.split(text)
                if _FORM.search(line) and _LOCATION.search(line) and any(p.search(line) for p in states)
                and not (self.form_kinds and any(p not in self.form_kinds and p.search(line) for p in _FORM_KINDS))
            )
        # Each requested dimension must agree. The request can supply a
        # missing dimension, but cannot override a stated alternative.
        if not self.restrictions:
            return text
        explicit = []
        conflict = False
        for axis, required in self.restrictions:
            values = list(axis.finditer(text))
            if values:
                explicit.append(required)
                conflict |= any(not required.fullmatch(value[0]) for value in values)
            elif not required.search(request):
                return ""
        if not conflict:
            return text
        kept = [part for part in _CLAIM.split(text) if all(p.search(part) for p in explicit)]
        # Keep a short explicit limitation and what was tested instead.
        if any(_NOT_CHECKED.search(part) for part in kept) and len(text) <= 360:
            return text
        return "\n".join(kept)

    def replaced(self, text: str) -> bool:
        return bool(_REPLACEMENT.search(text) and _NEW_BEHAVIOUR.search(text)
                    and not _UNCONFIRMED.search(text) and len(self.shared(text)) >= 2)

    def shared(self, text: str) -> frozenset[re.Pattern[str]]:
        words = text.replace("_", " ")
        return frozenset(p for p in self.topics if p.search(words))

    def supports_translation(self, text: str, request: str) -> bool:
        """A repeated heading can locate a project but cannot supply an answer."""
        shared = self.shared(text)
        if not shared or (self.asks_risk and not _RISK_ANSWER.search(text)):
            return False
        if self.structured:
            # An unlabelled foreign-language title supplies no context.
            # Require the actual object and two distinct facets in the reply.
            if not self.structured.search(text) or len(shared) < 2:
                return False
            if self.structured is _INCIDENT_SYMBOL and not _incident_report(text):
                return False
        topics = shared | self.shared(request)
        return len(topics) >= 2 and (not self.requested_objects or not topics.isdisjoint(self.requested_objects))

    def score(self, text: str) -> float:
        shared = self.shared(text)
        # An arbitrary source file or causal connective is not evidence
        # that the answer discusses the object requested.
        signals = sum(bool(p.search(text)) for p in self.features) if shared else 0
        return len(shared) + 2 * signals


def without_platform_versions(text: str) -> str:
    """A platform followed by a version isn't part of the project name."""
    return _VERSIONED.sub(" ", text)
