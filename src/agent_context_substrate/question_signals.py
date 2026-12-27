"""Local, bilingual cues for ranking evidence, never for generating answers."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re

from .evidence_scope import qualifiers
from .project_questions import ProjectQuestion, without_platform_versions
from .task_evidence import different_step


_NAME = re.compile(r"(?<![a-zA-Z0-9._])[A-Z][A-Za-z0-9]{2,}(?![a-zA-Z0-9._])")
_GENERIC = frozenset("""
    Are After Before Both Can Check Compare Could Current Confirm Did Does During Explain Find First
    For From Give Has Have How Initial Last Latest List Measure Most New Now Only Original Our
    Please Record Show Should Since Still Tell That The Then This Was Were What When Which Who
    Where Why Will Would Write You Desktop Mobile Web Production Staging Sandbox Test Error
    Invalid Failed Unable Open Save Make Release Report Previous Your Using According Following
""".split())


def subject_names(query: str) -> tuple[str, ...]:
    """Proper names, distinct from all-caps file types and compound identifiers."""
    query = without_platform_versions(query)
    query = re.sub(r"\b(?:Daily|Monthly|Weekly|Annual)\s+(?=[A-Z]{2,})", " ", query)
    return tuple(dict.fromkeys(
        value for value in _NAME.findall(query)
        if value not in _GENERIC and not value.isupper() and any(c.islower() for c in value)
    ))


def named_subject(query: str) -> re.Pattern[str] | None:
    names = subject_names(query)
    if len(names) >= 2:
        # Match a contiguous project name as a phrase. A common first word
        # must not admit its sibling, and separated alternatives are distinct.
        phrase = r"[ \t]+".join(map(re.escape, names))
        if re.search(phrase, query):
            return re.compile(r"(?<![a-z0-9_])" + phrase + r"(?![a-z0-9_])", re.I)
    if len(names) != 1:
        return None
    # English sentence-initial capitals alone are weak evidence of a
    # proper name (usually an imperative such as "Resume" or "Describe").
    name = names[0]
    if name.istitle() and not re.search(r"[가-힣]", query):
        if all(part.lstrip().startswith(name) or name not in part for part in re.split(r"[.!?]\s+", query)):
            return None
    # Prefix matching is useful for word endings, unsafe for different
    # product names that happen to share a stem.
    return re.compile(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])", re.I)


# Corroborating cues, not a dictionary for expanding the candidate set.
# A word such as "file" should not select every document in every project.
_CONCEPTS = (
    r"가져오|가져왔|가져온|불러오|임포트|\b(?:re)?import\w*\b",
    r"내보내|내보낸|추출|\bexport\w*\b",
    r"재시도|다시\s*(?:실행|시도)|\bretr(?:y|ied|ies|ying)\b",
    r"중복|두\s*번|\b(?:twice|duplicat\w*|repeated|zero new)\b",
    r"실패|오류|에러|예외|\b(?:error|fail\w*|exception|stopped)\b|[a-z]Error\b",
    r"파일명|파일\s*이름|\bfile[ -]?name\b",
    r"수정|교정|개정|바꿨|정정|\b(?:revision|change[ds]?|correct\w*|fix\w*)\b",
    r"날짜|일자|일시|발행일|\b(?:dates?|timestamp)\b",
    r"시각|타임스탬프|\b(?:time|timestamp|time stamp)\b",
    r"다운로드|내려받|\bdownload\w*\b",
    r"업로드|올리기|\bupload\w*\b",
    r"검수|품질\s*검사|\b(?:qc|quality control)\b",
    r"스캔|스캐너|\bscan(?:s|ned|ner|ning)?\b",
    r"평판|\bflatbed\b",
    r"빠진|누락|없어진|\b(?:missing|omitted|absent)\b",
    r"대기열|큐(?:가|에서|에|를|\s)|\bqueues?\b",
    r"영수증|\breceipts?\b",
    r"순번|일련\s*번호|\b(?:assign\w* (?:a )?number|sequence number|serial number)\b",
    r"리허설|예행연습|\brehearsal[s]?\b",
    r"입구|출입구|\bentrances?\b",
    r"배정|\bassign\w*\b",
    r"태그|꼬리표|\btags?\b",
    r"원본|원문|\boriginals?\b",
    r"필드|열(?:에서|을|은|로|의)\b|\b(?:fields?|columns?)\b",
    r"(?:식별|조회|예약|접근|기본|외래|인증|참조)\s*키|\b(?:primary|foreign|access|lookup|reference) key\b",
    r"단축키|키보드|\b(?:keyboard|hotkeys?|shortcuts?)\b",
    r"미리\s*보기|다시 그리|렌더|그리기|\b(?:preview\w*|render\w*)\b",
    r"인쇄|출력|\bprint\w*\b",
    r"가격|단가|판매가|\b(?:prices?|pricing)\b",
    r"엑셀|스프레드시트|\b(?:excel|xlsx?|spreadsheet)\b",
    r"필수|요구|요건|조건|\b(?:must|requirements?|required|asked for|asked us)\b",
    r"이유|원인|왜|때문|\b(?:reason|why|because|cause\w*|due to)\b",
    r"형식|포맷|확장자|\b(?:format|encoding|extension)\b",
    r"용량|저장\s*공간|크기|\b(?:size|storage|space|[kmgt]i?b)\b",
    r"당초|처음|최초|초기(?!화)|첫\s*(?:시도|배포)|\b(?:first|initial|original)\b",
    r"최종|변경\s*후|재설치|교체|최신|\b(?:latest|updat\w*|current|replacement)\b",
    r"실제|실측|현장|\b(?:actual|real|measured|live)\b",
    r"시연|데모|모의|샘플|\b(?:demo|walkthrough|sample|simulation)\b",
)
_PATTERNS = tuple(re.compile(rule, re.I) for rule in _CONCEPTS)
_PREDICATES = frozenset(p for p in _PATTERNS if p.search("why required original initial latest actual"))
_FILE_REQUEST = re.compile(
    r"(?:어느|무슨|어떤)\s*파일|파일\s*(?:경로|위치|이름|명)|\b(?:what|which) file\b|\bfile[ -]?name\b", re.I
)
_FILE = re.compile(r"(?<![\w-])[\w-]+\.[a-z]{1,8}(?![a-z0-9])", re.I)
_QUERY_REQUEST = re.compile(r"쿼리\s*(?:문자열|파라미터|매개변수)|\bquery (?:strings?|parameters?)\b", re.I)
_QUERY_VALUE = re.compile(r"[?&][a-z0-9_.-]+=[^\s&\x60]+", re.I)
_COMMAND_REQUEST = re.compile(r"명령(?:어)?|커맨드|\b(?:cli|commands?)\b", re.I)
_COMMAND = re.compile(r"(?<![\w./-])[\w./-]+(?:[ \t]+[\w./-]+){0,3}[ \t]+--?[a-z][a-z0-9-]*\b", re.I)
_SHEET_REQUEST = re.compile(
    r"(?:워크북|엑셀|통합\s*문서|스프레드시트)\s*(?:탭|시트)|\b(?:worksheet|workbook (?:tab|sheet))\b", re.I,
)
_SHEET_NAME = re.compile(r"워크시트|시트(?:명|에서|에|\s)|(?<![가-힣])탭(?:이|에|을|\s)|\b(?:worksheet|tab)\b", re.I)
_RESUME_REQUEST = re.compile(
    r"이어받|넘겨받|어디부터|이어서|교대|다음\s*(?:작업|단계|순서)|"
    r"\b(?:resume|pick up|left off|leave open|left open|loose ends?|handoff|next steps?)\b", re.I,
)
_RESUME_POINT = re.compile(
    r"부터\s*(?:남았|다시|확인|시작|보면|이어)|다음은|첫\s*(?:단계|작업)|"
    r"\b(?:resume (?:at|from|with)|start (?:at|with)|pick up (?:at|from)|next (?:step|task)|"
    r"still open|(?:check|step|task|item|test) remains)\b", re.I,
)
_DECISION_REQUEST = re.compile(
    r"이유|왜|근거|결정한\s*배경|\b(?:why|reason|rationale|motivation|trade-?offs?)\b", re.I,
)
_DECISION_REASON = re.compile(
    r"(?:기로\s*(?:했|정했|결정)|결정했|채택했|유지했|"
    r"\b(?:decided|agreed|chose|settled on|opted for)\b)"
    r"(?:[^.?!\n]{0,100}[.?!]\s+)?[^.?!\n]{0,130}(?:때문|도록|려면|(?:이|하|으|되|있|없|지)면\s|"
    r"\b(?:otherwise|if|because|to (?:allow|avoid|enable|prevent|keep)|so that)\b)", re.I,
)
_CONTROL_REQUEST = re.compile(
    r"(?:뭘|무엇을|어디를|어느|어떤).{0,12}(?:눌|누르|클릭|버튼)|\b(?:what|which|where).{0,28}(?:button|click|press)\b", re.I,
)
_CONTROL = re.compile(r"버튼|툴바|메뉴|누르|클릭|\b(?:toolbar|menu|click|button|press)\b", re.I)
_OPEN_REQUEST = re.compile(
    r"남은|다시\s*시작|이어[서갈]|아직|다음 작업|\b(?:resume|remaining|what (?:must|remains)|next steps?)\b", re.I,
)
_OPEN = re.compile(
    r"남은|미완료|해야|필요|다음 (?:단계|작업)|"
    r"\b(?:still need|remaining|to[- ]do|open action|next (?:task|step|action)|pending)\b", re.I,
)
_CHANGE = re.compile(
    r"철회|정정|취소하고|폐기|대체했|대신.{1,40}(?:하기로|합니다)|"
    r"\b(?:supersede[ds]?|withdrawn|retracted|replaced|revoked|corrected)\b", re.I,
)
_WITHDRAWAL = re.compile(
    r"철회(?:했|합|하|되)|폐기(?:했|합|하|되)|정정(?:했|합|하|되)|취소하고|"
    r"\b(?:supersedes?|withdrawn|retracted|revoked|corrected (?:to|from))\b", re.I,
)
_HYPOTHETICAL = re.compile(
    r"검토|제안|예정|여부|않|아니|[?？]|\b(?:not|never|maybe|should|would|if|proposed)\b", re.I,
)
_FORMAT_REQUEST = re.compile(r"형식|포맷|확장자|\b(?:format|encoding|extension)\b", re.I)
_FORMAT = re.compile(
    r"(?<![a-zA-Z0-9])(?:[A-Za-z]+[-_]?\d+[a-z0-9]*|(?![KMGT]i?B(?![a-zA-Z0-9]))[A-Z]{2,}|[A-Z][a-z]+[A-Z][A-Za-z]*)"
    r"(?![A-Za-z0-9])"
)
_EFFECT = re.compile(r"달라|장단점|영향|부작용|단점|트레이드오프|\b(?:effect|trade[- ]?off|downside)\b", re.I)
_TRADEOFF = re.compile(
    r"(?:다만|하지만|대신|반면).{0,90}(?:증가|늘|줄|감소|위험|느려|악화|손실)|"
    r"\b(?:trade[- ]?off|downside|at the cost of)\b", re.I,
)
_DIMENSION = re.compile(r"몇\s*(?:곳|개|건|차례|명|회|번)|\bhow many\b", re.I)
_NUMBER_RESULT = re.compile(r"\d+\s*(?:곳|개|건|차례|명|회|번)|\d+\s*/\s*\d+")
_EXISTING = re.compile(r"기존|이미|예전|이전|\b(?:previous|existing|old)\b", re.I)
_DURATION = re.compile(r"\bhow long\b|얼마나\s*걸|걸린\s*시간|\b(?:latency|duration|time taken)\b", re.I)
_MEDIA = (
    re.compile(r"\be-?mails?\b|이메일|전자우편", re.I),
    re.compile(r"\b(?:print|printing|printout|paper|printed|printer)\b|인쇄|출력물|프린터", re.I),
    re.compile(r"\b(?:sms|text message)\b|문자\s*메시지", re.I),
)
_CHANNEL_BREAK = re.compile(r",?\s+(?:but|whereas|and|while|반면|하지만)\s+|(?:이고|였고|이며|지만)[, ]+|,\s+", re.I)
_VALIDATION = re.compile(r"검증|유효성|\bvalidat\w*\b", re.I)
_REJECTED = re.compile(r"거절|거부|반려|실패|오류|탈락|\b(?:reject\w*|invalid|fail\w*)\b", re.I)
_COLUMN = re.compile(r"컬럼|열(?:에|의|이|로|은|과|을)|필드|코드|\b(?:column|field|code)\b", re.I)
_CATEGORY = re.compile(r"(?<![a-zA-Z0-9_])[A-Z]{2,}(?:_[A-Z0-9]+)+(?![a-zA-Z0-9_])")
_CHECK_FIELDS = tuple(re.compile(pattern, re.I) for pattern in (
    r"가격|단가|판매가|\b(?:prices?|pricing)\b",
    r"수량|개수|갯수|\b(?:quantity|qty|item count)\b",
    r"날짜|일자|\bdates?\b",
    r"이메일|메일\s*주소|\be-?mail\b",
    r"전화번호|연락처|\bphone\b",
    r"우편번호|\b(?:postal|zip) code\b",
))


def validation_topics(question: str) -> tuple[re.Pattern[str], ...]:
    """A rejection table question may ask for both a column and its categorical value."""
    if not (_VALIDATION.search(question) and _REJECTED.search(question) and _COLUMN.search(question)):
        return ()
    return tuple(p for p in _CHECK_FIELDS if p.search(question))


def conflicting_validation(topics: tuple[re.Pattern[str], ...], text: str) -> bool:
    """A code for a different field cannot answer this validation question."""
    return bool(topics and _CATEGORY.search(text) and not any(p.search(text) for p in topics)
                and any(p.search(text) for p in _CHECK_FIELDS if p not in topics))


def validation_answer(topics: tuple[re.Pattern[str], ...], request: str, text: str) -> bool:
    """Require the same field in the failed check and its own coded answer."""
    if not topics or not (_VALIDATION.search(request) and _REJECTED.search(request) and _COLUMN.search(request)):
        return False
    return any(
        _CATEGORY.search(line) and any(term.search(request) and term.search(line) for term in topics)
        for line in re.split(r"[\n;]|(?<=[.?!])\s+", text)
    )


def translated_support(question: str, request: str, answer: str) -> int:
    """Credit shared concepts after the bilingual request itself is verified."""
    related = [p for p in _PATTERNS if p not in _PREDICATES and p.search(question)]
    if not any(p.search(answer) for p in related):
        return 0
    return min(2, sum(bool(p.search(answer) or p.search(request)) for p in related))


@dataclass(frozen=True)
class QuestionSignals:
    subject: re.Pattern[str] | None
    concepts: tuple[re.Pattern[str], ...]
    cues: tuple[re.Pattern[str], ...]
    asks_count: bool
    existing: bool
    medium: re.Pattern[str] | None
    project: ProjectQuestion | None = None

    @classmethod
    def parse(cls, query: str, *, workspace: str = "") -> QuestionSignals:
        cues = tuple(pattern for request, pattern in (
            (_FILE_REQUEST, _FILE), (_OPEN_REQUEST, _OPEN), (_EFFECT, _TRADEOFF), (_CONTROL_REQUEST, _CONTROL),
            (_FORMAT_REQUEST, _FORMAT), (_QUERY_REQUEST, _QUERY_VALUE), (_COMMAND_REQUEST, _COMMAND),
            (_SHEET_REQUEST, _SHEET_NAME), (_RESUME_REQUEST, _RESUME_POINT),
            (_DECISION_REQUEST, _DECISION_REASON),
        ) if request.search(query))
        subject = (re.compile(r"(?<![a-z0-9_])" + re.escape(workspace) + r"(?![a-z0-9_])", re.I)
                   if workspace else named_subject(query))
        concepts = tuple(pattern for pattern in _PATTERNS if pattern.search(query)) if subject else ()
        media = [m for m in _MEDIA if m.search(query)] if _DURATION.search(query) else []
        return cls(subject, concepts, cues, bool(_DIMENSION.search(query)), bool(_EXISTING.search(query)),
                   media[0] if len(media) == 1 else None, ProjectQuestion.parse(query, workspace) if workspace else None)

    def corroboration(self, text: str, request: str = "") -> float:
        if self.subject and _FORMAT in self.cues:
            text = self.subject.sub(" ", text)
        matched = {pattern for pattern in self.concepts if pattern.search(text)}
        score = len(matched) + 2 * sum(bool(cue.search(text)) for cue in self.cues)
        if self.project and _RESUME_POINT in self.cues and _RESUME_POINT.search(text):
            # A handoff can name the step only in the question, then
            # specify its restart point in the reply.
            score += 2
        if self.project:
            score += self.project.score(text)
        if _FORMAT in self.cues and _FORMAT.search(re.split(r"[.!?\n]", text, maxsplit=1)[0]):
            score += 1
        if matched and request and len(self.concepts) > len(matched):
            # A translated response can omit the field name supplied in
            # the original request. Require a shared concept in the answer
            # before crediting the other facets of that same turn.
            supplied = {pattern for pattern in self.concepts if pattern.search(request)}
            if matched & supplied:
                score += min(2, len(supplied - matched))
        return score

    def shared_topic(self, text: str) -> bool:
        """A reason, an open task or a code symbol alone supplies no subject."""
        return bool((self.project and self.project.shared(text))
                    or any(p not in _PREDICATES and p.search(text) for p in self.concepts))

    def channel_evidence(self, clauses: Iterable[str], request: str) -> str:
        """A short, unlabelled response may inherit a single, unambiguous channel."""
        medium = self.medium
        if medium is None:
            return "\n".join(clauses)
        matched = []
        implicit = []
        mentions_other = False
        for clause in clauses:
            if any(p.search(clause) for p in _MEDIA if p is not medium):
                mentions_other = True
                matched.extend(
                    part.strip() for part in _CHANNEL_BREAK.split(clause)
                    if medium.search(part) and not any(p.search(part) for p in _MEDIA if p is not medium)
                )
            elif medium.search(clause):
                matched.append(clause.strip())
            else:
                implicit.append(clause.strip())
        if matched:
            return "\n".join(matched)
        if not mentions_other and medium.search(request) and not any(p.search(request) for p in _MEDIA if p is not medium):
            return "\n".join(implicit)
        return ""

    def revision(self, text: str) -> bool:
        if self.project and self.project.replaced(text):
            return True
        return bool(self.subject and any(
            _CHANGE.search(line) and any(p.search(line) for p in self.concepts)
            for line in text.splitlines()
        ))

    def answer_weight(self, clause: str) -> int:
        """A number elsewhere in the same report doesn't quantify this claim."""
        if not clause:
            return 0
        return 2 + 2 * bool(self.asks_count and _NUMBER_RESULT.search(clause)) + 2 * bool(
            self.existing and _EXISTING.search(clause)
        )

    def precise_answer(self, clause: str) -> bool:
        return bool(self.asks_count and _NUMBER_RESULT.search(clause))

    def superseded(
        self, words: Iterable[str], samples: Iterable[tuple[int, str, str, float | None]],
    ) -> set[int]:
        """Suppress earlier versions of an explicitly withdrawn, named claim.

        Require overlap on the actual assertion, not terms scattered across a
        report. No derived withdrawal is persisted or used for history queries.
        """
        if not self.subject:
            return set()
        candidates = [(i, text, context, stamp) for i, text, context, stamp in samples if stamp is not None]
        excluded = set()
        if self.project:
            # A change of behaviour may be reported in another language.
            # Only retire an older statement if the explicit change covers
            # its entire subject in the same environment, with a known time.
            project_rows = [
                (i, text, stamp, qualifiers(text) or qualifiers(context))
                for i, text, context, stamp in candidates if self.subject.search(context)
            ]
            changes = [(stamp, fields, self.project.shared(text), text) for _, text, stamp, fields in project_rows
                       if self.project.replaced(text)]
            if changes:
                local_terms = frozenset(w for w in words if re.search("[가-힣]", w))
                for i, text, stamp, fields in project_rows:
                    shared = self.project.shared(text)
                    if len(shared) >= 2 and any(
                        stamp < when and fields == scope and shared <= topics
                        and not different_step(local_terms, text, updated)
                        for when, scope, topics, updated in changes
                    ):
                        excluded.add(i)
        if not any(_WITHDRAWAL.search(text) for _, text, _, _ in candidates):
            return excluded
        terms = [t for t in words if len(t) >= 2 and not self.subject.fullmatch(t)]
        clauses = []
        replacements = []
        for i, text, context, stamp in candidates:
            if not (self.subject.search(text) or self.subject.search(context)):
                continue
            for line in re.split(r"[\n;]+|(?<=[.?!])\s+", text):
                lower = line.casefold()
                matched = frozenset(t for t in terms if t in lower)
                if len(matched) < 2:
                    continue
                facets = frozenset(p for p in self.concepts if p.search(line))
                if not facets:
                    continue
                fields = qualifiers(line) or qualifiers(context)
                entry = (i, stamp, fields, matched, facets)
                if _WITHDRAWAL.search(line) and not _HYPOTHETICAL.search(line):
                    replacements.append(entry)
                else:
                    clauses.append(entry)
        return excluded | {
            i for i, stamp, fields, matched, facets in clauses
            if any(
                i != new and stamp < changed and fields == scope and len(matched & targets) >= 2 and facets & labels
                and len(matched - targets) < 2
                for new, changed, scope, targets, labels in replacements
            )
        }
