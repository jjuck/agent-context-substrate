"""Compare scoped statements about a named quantity, without rewriting history."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re

from .evidence_scope import EvidenceScope, qualifiers


_CHANGE = re.compile(
    r"(?:정정|수정|갱신|변경|조정|교체|확정|개정)(?:했|한|합|하였|되었|됐|된|됨|함|해 두)|"
    r"(?:재설치|교체|변경|수정|패치)\s*(?:이후|후|뒤)|"
    r"\b(?:corrected|amended|revised|increased|reduced|updated|changed|replaced|adjusted|now)\b", re.I,
)
_UNCERTAIN = re.compile(
    r"검토|예정|제안|아직|여부|않|아니|취소|보류|[?？]|\b(?:pending|no|not|never|maybe|should|would|if|proposed)\b",
    re.I,
)
_METRICS = tuple(re.compile(expr, re.I) for expr in (
    r"만료|유효\s*(?:기간|시간)|\b(?:expir\w*|validity|ttl)\b",
    r"처리량|\bthroughput\b",
    r"지연|응답\s*시간|\b(?:latency|response time)\b",
    r"제한\s*시간|타임아웃|\btime[ -]?out\b",
    r"대기|유예|\b(?:grace|wait\w*)\b",
    r"보관|보존|남기|\b(?:retain\w*|retention|keep)\b",
))
_OPERATIONS = tuple(re.compile(expr, re.I) for expr in (
    r"보고서|리포트|\breports?\b",
    r"검사|점검|\binspections?\b",
    r"재시도|\bretr(?:y|ies)\b",
    r"갱신|새로\s*고침|(?<![a-z])(?:renew\w*|refresh\w*|heartbeat)\b",
    r"내려받|다운로드|\bdownloads?\b",
    r"업로드|올리기|\buploads?\b",
    r"로그인|인증|\b(?:log[ -]?in|sign[ -]?in|authentication)\b",
    r"결제|체크아웃|\b(?:checkout|payment)\b",
    r"검색|검색어|\b(?:search|query|lookup)\b",
    r"인덱싱|색인|\bindex(?:ing)?\b",
    r"백업|\bback[ -]?up\b",
    r"동기화|\bsync(?:hronization)?\b",
))
_CONCEPTS = _METRICS + _OPERATIONS
_MEDIA_TYPES = tuple(re.compile(p, re.I) for p in (
    r"\b(?:images?|photos?|pictures?)\b|이미지|사진",
    r"\bvideos?\b|동영상|비디오",
    r"\b(?:audio|sounds?)\b|오디오|음성|소리",
))
_METRIC_NOUN = re.compile(
    r"기준|상한|측정|실측|지연|얼마|시간|현재|최종|설정|환경|간격|걸린|몇|"
    r"\b(?:latency|duration|time|response|limit|threshold|delay|measured|result|test|testing|"
    r"server|value|many|long|number|total|ms|milliseconds?|seconds?|minutes?|hours?|p\d+)\b", re.I,
)
_PARTICLE = re.compile(r"(?:에서(?:는|만|도)?|으로(?:는|만|도)?|에만|에도|에는|까지|[은는이가을를의와과에로도])$")
_TERM = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]+|[가-힣]{2,}|\d+(?:번|호|층|채널)")
_ORDINAL = re.compile(r"\d+(?:번|호|층|채널)$")
_FIELD = re.compile(r"""(?<![a-z0-9_-])([a-z][a-z0-9_-]*[-_]ms)["']?\s*[:=]\s*["']?\d""", re.I)
_PREDICATE = re.compile(r"(?:합니다|했습니다|입니다|였습니다|됩니다|합니다만|하도록|되도록|됩니다만)$")
_GENERIC = frozenset("""
    current currently latest original now previous early final actual updated interval period
    the was are has have been will for from new first set value changed corrected amended revised we to is it
    최근 현재 이전 최신 초기 기존 변경 수정 정정 이후 최종 기준 얼마 얼마나 시간 이번 확인 지금 으로
""".split())


def _labels(text: str) -> frozenset[str]:
    words = set()
    for word in _TERM.findall(text.casefold()):
        if _PREDICATE.search(word) or _CHANGE.fullmatch(word):
            continue
        stem = _PARTICLE.sub("", word)
        words.add(stem if len(stem) >= 2 else word)
    return frozenset(words - _GENERIC)


@dataclass(frozen=True)
class MeasurementTopic:
    """A workspace isn't evidence that an unrelated value answers this question."""
    metrics: tuple[re.Pattern[str], ...]
    operations: tuple[re.Pattern[str], ...]
    names: frozenset[str]
    media: tuple[re.Pattern[str], ...]

    @classmethod
    def parse(cls, words: tuple[str, ...]) -> MeasurementTopic:
        query = " ".join(words)
        return cls(
            tuple(p for p in _METRICS if p.search(query)),
            tuple(p for p in _OPERATIONS if p.search(query)),
            frozenset(word for word in _labels(query) if not qualifiers(word) and not _METRIC_NOUN.search(word)),
            tuple(p for p in _MEDIA_TYPES if p.search(query)),
        )

    def supports(self, text: str, request: str, unit: re.Pattern[str]) -> bool:
        metrics, operations, names = self.metrics, self.operations, self.names
        # A failed operation and the timing of a successful fallback often
        # occupy one sentence. Do not use the first operation for the latter.
        parts = re.split(r",?\s+(?:and|but|while|whereas|then|반면|그리고)\s+|,\s+", text, flags=re.I)
        measured = [s for s in parts if unit.search(s)] if len(parts) > 1 else []
        statement = (measured[0] if len(measured) == 1 else text).replace("_", " ")
        context = request.replace("_", " ")
        if self.media:
            source = statement if any(p.search(statement) for p in _MEDIA_TYPES) else context
            if not any(p.search(source) for p in self.media):
                return False
        if metrics and not any(p.search(statement) for p in metrics) and any(p.search(statement) for p in _METRICS):
            return False
        if operations:
            if any(p.search(statement) for p in operations):
                return True
            if any(p.search(statement) for p in _OPERATIONS if p not in operations):
                return False
            return any(p.search(context) for p in operations) or len(names & _labels(statement)) >= 2
        if names:
            return bool(names & _labels(f"{statement} {context}"))
        return any(p.search(f"{statement} {context}") for p in metrics)


@dataclass(frozen=True)
class _Measurement:
    index: int
    terms: frozenset[str | re.Pattern[str]]
    labels: frozenset[str]
    scope: frozenset[str]
    stamp: float | None
    amended: bool
    source: str
    amount: str
    field: str


def excluded_measurements(
    scope: EvidenceScope, subject: re.Pattern[str] | None, words: tuple[str, ...],
    samples: Iterable[tuple[int, str, str, float | None, str]],
) -> set[int]:
    """Discard weaker matches and explicitly amended values for the same field.

    The caller has already resolved subject and unit. Multiple quantities,
    comparisons and long multi-claim sources are not interchangeable samples.
    """
    if not subject or not scope.unit or scope.alternatives or scope.comparing:
        return set()
    query = " ".join(words)
    requested = _labels(subject.sub(" ", query)) | scope.ordinals
    cues = [cue for cue in _CONCEPTS if cue.search(query)]
    # Repeated samples commonly differ only at the value. Compare the
    # value-free descriptions first. No field can dominate an identical
    # description, even if the samples have different environments.
    candidates = []
    labels_by_form = {}
    matches = set()
    changed = False
    for i, text, request, stamp, source in samples:
        if "\n" in text or not (value := scope.unit.search(text)) or scope.unit.search(text, value.end()):
            continue
        form = text[:value.start()] + " " + text[value.end():]
        if form not in labels_by_form:
            labels_by_form[form] = _labels(subject.sub(" ", form))
        labels = labels_by_form[form]
        matched = (requested & labels) | frozenset(cue for cue in cues if cue.search(text))
        matches.add(matched)
        amendment = bool(_CHANGE.search(text) and not _UNCERTAIN.search(text))
        changed |= amendment
        candidates.append((i, text, request, stamp, source, labels, matched, value, amendment))
    if len(candidates) < 2 or (not changed and (len(matches) == 1 or all(len(m) < 2 for m in matches))):
        return set()
    rows = []
    for i, text, request, stamp, source, labels, matched, value, amendment in candidates:
        rows.append(_Measurement(
            i, matched, labels, qualifiers(text) or qualifiers(request), stamp,
            amendment,
            source, "".join(value.group().casefold().split()),
            field[1].casefold() if (field := _FIELD.search(text)) else "",
        ))
    # A word like "delay" beside a different operation is weaker than
    # "cooling delay". Restrict comparisons to the same environment.
    supported = {(row.scope, row.terms) for row in rows if len(row.terms) >= 2}
    excluded = {
        row.index for row in rows
        if any(row.scope == fields and row.terms < terms for fields, terms in supported)
    }
    if scope.historical:
        return excluded
    changes = [row for row in rows if row.amended and row.index not in excluded and row.stamp is not None]
    retired = {}
    for row in rows:
        if row.stamp is None or row.index in excluded:
            continue
        for change in changes:
            if row.stamp >= change.stamp or row.scope != change.scope or not row.terms.intersection(change.terms):
                continue
            if any(_ORDINAL.fullmatch(t) for t in row.labels ^ change.labels):
                continue
            common = row.labels & change.labels
            if row.field and change.field and row.field != change.field:
                continue
            if (row.field and row.field == change.field) or (
                len(common) >= 2 and (row.labels <= change.labels or change.labels <= row.labels)
            ):
                excluded.add(row.index)
                retired.setdefault((row.source, row.scope, row.amount), []).append((row, change.stamp))
                break
    # A later turn in the original session may merely repeat the old amount
    # with an abbreviated label. Never transfer that inference to another
    # source, a new measurement, or a different numbered subject.
    for row in rows:
        if row.index in excluded or row.stamp is None or not row.terms:
            continue
        for old, changed_at in retired.get((row.source, row.scope, row.amount), ()):
            if (row.stamp < changed_at and row.terms & old.terms and len(row.labels & old.labels) >= 2
                    and not any(_ORDINAL.fullmatch(t) for t in row.labels - old.labels)):
                excluded.add(row.index)
                break
    return excluded
