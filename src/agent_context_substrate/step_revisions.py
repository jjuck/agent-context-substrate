"""Reconcile an earlier check with a later, explicit report about that same step."""

from __future__ import annotations

from collections.abc import Callable
import re

from .evidence_scope import qualifiers
from .observed_step import confirmed_step, step_outcome
from .task_evidence import Observation, shift


_STATUS = re.compile(
    r"상태|상황|해결(?:됐|되었|했|된)|성공(?:했|한|여부)|확인(?:됐|되었|했)|검증(?:됐|되었|했)|"
    r"\b(?:status|resolved|fixed|working|succeeded|confirmed|verified|succeed)\b|\b(?:did|does)\b.{1,80}\bwork\b",
    re.I,
)
_DETAILS = re.compile(
    r"그때|당시|했었|됐었|이력|내역|원인|이유|방법|어떻게|왜|어떤|무슨|커밋|비교|전후|모두|"
    r"\b(?:how|why|commit|history|timeline|compare|both|original|at the time)\b", re.I,
)
_UNCHECKED = re.compile(
    r"(?P<step>[^?？!\n;:]{2,156}?)"
    r"(?:(?:은|는|이|가|을|를)?\s*(?:아직\s*)?(?:미확인|미검증|확인되지\s*않았|검증되지\s*않았)"
    r"(?:\s*상태)?(?:입니다|이다|이에요|습니다|음)?"
    r"|\s+(?:(?:is|was|remains?)\s+)?(?:still\s+)?(?:unverified|unconfirmed|not (?:yet )?(?:verified|confirmed)))"
    r"[.。]?", re.I,
)
_WORD = re.compile(r"[a-z0-9]+(?:[_.-][a-z0-9]+)*|[가-힣]+")
_PARTICLE = re.compile(r"(?<=[가-힣])(?:에서는|에서|에는|[은는을를의에])$")
_SKIP = frozenset("the an is has did was does it this that now current status latest last still yet "
                  "현재 상태 상황 이번 지난번 아직 지금 최신".split())
_REQUEST_VERBS = frozenset("verify confirm check please again retry fix retest and "
                           "수정하고 확인해 확인해줘 검증해 검증해줘 점검해 점검해줘 다시 줘".split())
_SIMULATED = re.compile(
    r"모의|모사|시뮬레(?:이션|이터)|가상\s*장비|테스트\s*전용|합성\s*(?:자료|데이터)|"
    r"\b(?:mock(?:ed)?|simulat(?:ed|ion|or)|emulat(?:ed|ion|or)|fake|synthetic|dry[ -]run|test[ -]only)\b", re.I,
)
_RESULT = re.compile(r"성공|실패|확인했|검증했|\b(?:succeeded|failed|verified|confirmed|passed)\b", re.I)
_BOUNDARY = re.compile(r"[\n;]+|(?<=[.?!。])\s+")
_EXAMPLE = re.compile(r"예시|가정|예상\s*결과|\b(?:example|hypothetical|sample output|expected result)\b", re.I)


def status_question(query: str) -> bool:
    return bool(_STATUS.search(query) and not _DETAILS.search(query))


def _words(text: str) -> tuple[str, ...]:
    return tuple(w for raw in _WORD.findall(text.casefold()) if (w := _PARTICLE.sub("", raw)) not in _SKIP)


def _same_step(old: tuple[str, ...], new: tuple[str, ...], context: set[str]) -> bool:
    # Permit an explicitly named project in the new report only if the
    # question and earlier request both name it. Keep the original word order.
    i = 0
    for word in new:
        if i < len(old) and word == old[i]:
            i += 1
        elif word not in context:
            return False
    return i == len(old)


def _scope_words(row: Observation, step: tuple[str, ...]) -> tuple[str, ...]:
    # "Verify failover on the backup unit" and "… on the primary unit"
    # can produce identical short reports. Keep request-only scope words.
    return tuple(w for w in _words(row.request) if w not in step and w not in _REQUEST_VERBS)


def _environment(row: Observation) -> tuple:
    # A neighboring sentence may name the environment for an entire report.
    text = row.original or row.body
    return (
        qualifiers(text) | qualifiers(row.request), shift(text, row.request),
        bool(_SIMULATED.search(text) or _SIMULATED.search(row.request)),
    )


def _named_alternative(left: tuple[str, ...], right: tuple[str, ...], asked: set[str]) -> bool:
    """Two otherwise identical requests name different units. Only one was requested."""
    if len(left) != len(right):
        return False
    differences = [(a, b) for a, b in zip(left, right) if a != b]
    return len(differences) == 1 and differences[0][1] in asked and differences[0][0] not in asked


def _checks(row: Observation, asked: set[str]) -> list[tuple[tuple[str, ...], str]]:
    """Do not retire a whole passage on the strength of one of several open checks."""
    if not row.answer or row.stamp is None or _EXAMPLE.search(row.original or row.body):
        return []
    checks = []
    pending = 0
    for part in _BOUNDARY.split(row.body):
        part = part.strip()
        if m := _UNCHECKED.fullmatch(part):
            pending += 1
            step, state = m["step"], "pending"
        elif outcome := step_outcome(part):
            step, state = outcome
        elif step := confirmed_step(part):
            state = "checked"
        else:
            continue
        words = _words(step)
        if len(words) >= 2 and (state == "pending" or len(asked.intersection(words)) >= 2):
            checks.append((words, state))
    if pending > 1 or len(checks) != 1:
        return []
    if pending:
        # The passage may already contain a later outcome and supporting
        # details that cannot be separated from the open check.
        for line in _BOUNDARY.split(row.original or row.body):
            if (_RESULT.search(line) and not _UNCHECKED.fullmatch(line.strip())
                    and set(checks[0][0]).issubset(_words(line))):
                return []
    return checks


def resolved_checks(
    rows: list[Observation], query: str, related: Callable[[Observation, Observation], bool],
) -> set[int]:
    """Match the same check, not just two reports mentioning the project."""
    asked = set(_words(query))
    reports = [(row, words, state, _environment(row)) for row in rows for words, state in _checks(row, asked)]
    retired = set()
    answered = set()
    for old, before, previous, environment in reports:
        context = asked.intersection(_words(old.request))
        for new, words, state, scope in reports:
            if old.index == new.index or environment != scope or not _same_step(before, words, context):
                continue
            left, right = _scope_words(old, words), _scope_words(new, words)
            if left == right:
                # Confirmation can displace an open check. Reversing a
                # success or failure requires an explicit opposite outcome.
                if new.stamp <= old.stamp or state == "pending":
                    continue
                if previous != "pending" and {previous, state} != {"failure", "success"}:
                    continue
            elif before != words or not _named_alternative(left, right, asked):
                continue
            if not related(old, new):
                continue
            retired.add(old.index)
            answered.update((r.source, r.order, r.request) for r in (old, new) if r.order)
    # A verbatim question can outrank its answer on word overlap. Only
    # suppress the prompt immediately preceding either matched report.
    retired.update(r.index for r in rows if not r.answer and r.body == r.request
                   and (r.source, r.order + 1, r.request) in answered)
    return retired
