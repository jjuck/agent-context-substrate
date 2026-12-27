from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
import math
from typing import Protocol, TypeVar
import re


class _RankableHit(Protocol):
    source_type: str
    score: float
    title: str
    hit_id: str


T = TypeVar("T", bound=_RankableHit)


_HISTORY = re.compile(
    r"\b(?:historical|original(?:ly)?|initial(?:ly)?|formerly|previous(?:ly)?|before|earlier|history|as of)\b"
    r"|처음|당시|과거|이력|예전|초기(?!화)|최초|변경\s*전|수정\s*전|이전|(?:19|20)\d\d(?:년|\b)|\d{1,2}월", re.I,
)
_CURRENT = re.compile(
    r"\b(?:latest|newest|current(?:ly)?|now|updated|corrected|final|most recent)\b"
    r"|최신|현재|지금|최종|마지막|정정|최근|현행|바뀐|달라진|오늘\s*(?:부터|새로)|"
    r"(?<![가-힣])이제(?:는|부터)?(?![가-힣])|(?:새(?:로운)?\s+|개정된?\s*)(?:기준|규정|정책|지침)|"
    r"(?:규정|정책|지침)\s*개정\s*(?:이후|후|공지)|"
    r"(?:끝난|마친|종료한)\s*(?:뒤|후|다음)|(?:끝나고|마치고)|(?:변경|전환|수정|정정)\s*(?:후|뒤)", re.I,
)
_MIGRATION = re.compile(
    r"(?:프로젝트|서버|데이터|시스템|저장소|서비스|계정|파일|검색|경로|DB)\s*이전"
    r"(?=\s*(?:절차|과정|도중|도구|계획|작업|시점|할|하|과|을|시|은|후|중|때|에서|$))|"
    r"이전\s*(?:하다|하는|할\s*때)", re.I,
)
_CONTINUITY = re.compile(
    r"\b(?:still|remain|survive[sd]?|backwards? compatible|preserv\w+)\b|"
    r"그대로|여전히|계속\s*(?:열|쓸|사용|동작|유효)|유지되|보존되|호환되|재사용", re.I,
)
_TRANSITION = re.compile(
    r"\b(?:after|migration|upgrade|change[ds]?|update[ds]?|rebuild|existing|previous|old)\b|"
    r"(?:후|뒤)(?:에도?|로|부터)?\s|이후|바꾼|변경|교체|업데이트|기존|예전|이전", re.I,
)
_HISTORICAL_POINT = re.compile(
    r"\b(?:before|at the time|as of|historical|originally|initially)\b|"
    r"당시|처음|초기(?!화)|(?:변경|수정|전환)\s*전|비교|(?:19|20)\d\d(?:년|\b)|\d{1,2}월", re.I,
)
_REJECTED_PRIOR = re.compile(
    r"(?<![가-힣])(?:예전|이전)(?=\s+[^.!?？\n]{0,45}?(?:쓰|적|넣|입력하|기재하|사용하|적용하|사용해|반영하)"
    r"(?:[으하]?(?:면\s*안|지\s*(?:마|말|않))|서는\s*안))|"
    r"\b(?:do not|don't|never|must not|should not|shouldn't)\s+(?:re)?use\s+(?:the\s+)?(?:previous|earlier)\b",
    re.I,
)
_OPEN_TASK = re.compile(
    r"\b(?:leave|left)\s+(?:\w+\s+){0,2}open\b|"
    r"\b(?:loose ends?|still pending|next steps?|remains? to be done)\b", re.I,
)
_BEFORE_ACTION = re.compile(
    r"\bbefore\s+(?:checking|testing|starting|running|verifying|opening|reviewing|"
    r"(?:I|we)\s+(?:start|run|test|take|check|review|try|resume|return|continue|ship|go))\b", re.I,
)
_AFTER_CHANGE = re.compile(
    r"(?:(?:19|20)\d{2}년\s*)?(?:\d{1,2}월\s*)?\d{1,2}일\s+(?:\S+\s+){0,3}"
    r"(?:정정|수정|변경|조정|갱신|업데이트)\s*(?:이후|후|뒤)|"
    r"\bafter (?:the )?(?:19|20)\d\d-\d\d-\d\d (?:revision|change|correction|update)\b", re.I,
)
_PERIOD_END = r"(?=$|[\W\d]|부터|까지|보다|에도?|에는|과|와|은|는|의|을|를|말|초|분|치|대비)"
_WEEK_METRIC = r"(?=\s*(?:대비|비교|보다|실적|집계|통계|마감|기준|누계|총계|합계|동기|수치|같은\s*요일))"
_RELATIVE_PERIODS = tuple(
    (re.compile(previous, re.I), re.compile(present, re.I)) for previous, present in (
        (rf"어제|(?<![가-힣])전일{_PERIOD_END}|\byesterday\b",
         rf"오늘|(?<![가-힣])금일{_PERIOD_END}|\btoday\b"),
        # Bare 전주 frequently means the city. Do not turn its warehouse
        # records into historical readings without a period or comparison cue.
        (rf"(?:지난|저번)\s*주{_PERIOD_END}|(?<![가-힣])전주{_WEEK_METRIC}|\blast week\b",
         rf"이번\s*주{_PERIOD_END}|(?<![가-힣])금주{_WEEK_METRIC}|\bthis week\b"),
        (rf"(?:(?:지난|저번)\s*달|(?<![가-힣])전월){_PERIOD_END}|\blast month\b",
         rf"(?:이번\s*달|(?<![가-힣])(?:이달|당월)){_PERIOD_END}|\bthis month\b"),
        (r"작년|지난해|\blast year\b", r"올해|금년|\bthis year\b"),
    )
)


def opposing_periods(query: str, statement: str) -> bool:
    """Different relative labels are not interchangeable evidence for a count."""
    for past, present in _RELATIVE_PERIODS:
        if bool(past.search(query)) == bool(present.search(query)):
            continue
        other = present if past.search(query) else past
        if other.search(statement):
            return True
    return False


def asks_continuity(query: str) -> bool:
    """An old link that must still open is a question about today's behaviour."""
    return bool(_CONTINUITY.search(query) and _TRANSITION.search(query) and not _HISTORICAL_POINT.search(query))


def _historical_query(query: str, current: bool, change: re.Match[str] | None) -> bool:
    """Distinguish a time comparison from a comparison between environments."""
    if not current and any(past.search(query) for past, _ in _RELATIVE_PERIODS):
        return True
    # A dated change can be a milestone for a current question, but the
    # day of that change is itself a historical point.
    if change and re.search(
        r"당일|그날|그\s*시점|직후|\b(?:that day|on the same day|at that point)\b", query[change.end():], re.I,
    ):
        return True
    # An earlier document or artifact may still be governed by today's
    # policy. Keep real comparisons and explicit points in time historical.
    if (re.search(r"(?:현행|현재|지금|최신)\s*(?:기준|규정|정책|절차|방식|버전)", query)
            and re.search(r"(?:예전|이전)\s+(?:\S+\s+){0,2}(?:문서|양식|파일|기록|데이터|링크|장비)", query)
            and not _HISTORICAL_POINT.search(query)):
        return False
    # "Use the current revision. Don't use the previous one." is not a
    # request for both versions. Keep independent date and comparison cues.
    text = _MIGRATION.sub(" ", _AFTER_CHANGE.sub(" ", query) if change else query)
    if _OPEN_TASK.search(text):
        # "What is pending before checking X?" describes action order.
        # Dates, former values and comparison points remain historical.
        text = _BEFORE_ACTION.sub(" ", text)
    if (current if text == query else _CURRENT.search(text)) and not _HISTORICAL_POINT.search(text) and not re.search(
        r"\b(?:compare|versus|vs)\b|대비|전후|차이", text, re.I,
    ):
        text = _REJECTED_PRIOR.sub(" ", text)
    return bool(_HISTORY.search(text)) and not asks_continuity(query)


def query_timing(query: str) -> tuple[bool, int]:
    """A comparison may suppress recency ranking without requesting old evidence."""
    current = bool(_CURRENT.search(query))
    change = _AFTER_CHANGE.search(query)
    if _historical_query(query, current, change):
        return True, -1
    if current or change or asks_continuity(query) or _OPEN_TASK.search(query):
        return False, 1
    return False, -1 if re.search(r"비교|\b(?:compare|comparison|versus|vs)\b", query, re.I) else 0


def historical_query(query: str) -> bool:
    return query_timing(query)[0]


def temporal_preference(query: str) -> int:
    """Historical (-1), neutral (0), or explicitly current (1)."""
    return query_timing(query)[1]


def evidence_time(value: object) -> float | None:
    """Use the source clock, never a regenerated file's modification time."""
    if not value or isinstance(value, bool):
        return None
    try:
        stamp = float(str(value))
    except ValueError:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    if stamp >= 1e12:
        stamp /= 1000
    return stamp if math.isfinite(stamp) and 0 < stamp < 253402300800 else None


def positive_query(query: str) -> str:
    """Do not give an explicitly excluded alternative positive retrieval weight."""
    # Only strip a short leading alternative. Preserve topic-bearing prefixes
    # ("Atlas에서 ...") and queries without a substantive positive target.
    match = re.fullmatch(r"\s*(\S+(?:\s+\S+)?)\s+(?:말고|제외하고)[,\s]+(.+)", query, re.S)
    if match and not re.search(r"(?:에서|에서는|의|은|는)\s", match[1]):
        target = match[2].strip()
        if len(target) >= 2 and target not in {"뭐", "다른", "알려줘", "찾아줘", "보여줘"}:
            return target
    return query


def tokenize_query(query: str) -> list[str]:
    tokens = re.findall(r"[\w가-힣.-]+", query.lower())
    return [token for token in tokens if len(token) > 1]


def score_text(text: str, terms: list[str]) -> float:
    lower = text.lower()
    score = 0.0
    for term in terms:
        count = lower.count(term)
        if count:
            score += 1.0 + min(count - 1, 3) * 0.25
    if terms and all(term in lower for term in terms):
        score += 2.0
    return score


def make_snippet(text: str, terms: list[str], radius: int = 180) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    lower = compact.lower()
    positions = [lower.find(term) for term in terms if lower.find(term) >= 0]
    if not positions:
        return compact[: radius * 2]
    center = min(positions)
    start = max(0, center - radius)
    end = min(len(compact), center + radius)
    prefix = "..." if start else ""
    suffix = "..." if end < len(compact) else ""
    return f"{prefix}{compact[start:end]}{suffix}"


def source_rank(source_type: str) -> int:
    return {
        "recovery_brief": 0,
        "recovery_packet": 1,
        "wiki": 2,
        "packet": 3,
        "unit_summary": 4,
        "micro_summary": 5,
        "atom": 6,
        "topic_map_node": 6,
        "topic_map_edge": 7,
        "topic_map_path": 8,
        "promotion_candidate": 9,
        "wiki_patch": 10,
        "applied_patch": 11,
        "raw_message": 12,
    }.get(source_type, 99)


def rank_hits(hits: Iterable[T], *, source_priority_first: bool = False) -> list[T]:
    if source_priority_first:
        return sorted(hits, key=lambda hit: (source_rank(hit.source_type), -hit.score, hit.title, hit.hit_id))
    return sorted(hits, key=lambda hit: (-hit.score, source_rank(hit.source_type), hit.title, hit.hit_id))
