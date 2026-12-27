"""Recognize a reported step outcome without deciding overall completion."""

from __future__ import annotations

import re


_KO_END = r"(?:습니다|어요|어|다)[.!。！]?"
_KO_OUTCOME = re.compile(rf"(?P<step>.+?)(?:에|[은는이가])\s+(?P<outcome>성공|실패)(?:했|하였){_KO_END}")
_KO_CONFIRMATION = re.compile(rf"(?P<step>.+?)(?:까지|[을를이가])?\s+확인(?:했|하였|됐|되었){_KO_END}")
_EN_OUTCOME = re.compile(
    r"(?P<step>.+?)\s+(?:(?:has|have)\s+)?(?P<outcome>succeeded|failed)"
    r"(?P<scope>\s+(?:in|on|under|using|with)\s+[^,;.!?]+)?[.!]?", re.I,
)
_EN_CONFIRMATION = re.compile(r"(?:i|we)\s+(?:have\s+)?confirmed\s+(?:that\s+)?(?P<step>.+?)[.!]?", re.I)
_QUOTED = re.compile(r"[\x60\"“”「」『』]|(?<!\w)['‘’]|['‘’](?!\w)|^>")
_NON_STATEMENT = re.compile(r"[\n\r?？;；]|(?<=[.!。！])\s+\S")
_HYPOTHETICAL = re.compile(
    r"\b(?:could|would|should|might|may|will|possibly|probably|likely|apparently|reportedly|seems?|appears?|"
    r"suppose|assume|imagine|hypothetical|whether|if|unless|planned|claims?|said|says|heard|told)\b|"
    r"\b(?:for example|for illustration|(?:expected|sample) (?:output|result))\b|"
    r"예시|예를 들어|가령|가정|가설|(?:예상|기대)\s*(?:결과|출력)|가능성|아마|추정|"
    r"(?:다면|라면|으면|하면|되면|켜면|끄면|열면|닫으면|누르면|가면|오면|나면|쓰면)(?=\s|[,，])|"
    r"(?:할|하는|한|될|되는|된|일|인)\s*경우", re.I,
)
_FAILURE = re.compile(r"\bfailed\b|실패(?:했|하였|한\s*것|한\s*사실|였음을)", re.I)
_NONCURRENT_FAILURE = re.compile(
    r"(?P<en>.+?)\s+(?:"
    r"(?:(?:not|never|hasn['’]t|hadn['’]t)\s+failed|(?:did not|didn['’]t)\s+fail)|"
    r"failed,?\s+but\s+(?:(?:it|they)\s+)?(?:now works?|works? now|is now working|has recovered)"
    r")[.!]?|"
    r"(?P<denied>.+?)실패(?:한\s*(?:것(?:은|이)?|게|건)\s*아닙니다|하지\s*않았(?:습니다|어요))[.!。！]?|"
    r"(?P<resolved>.+?)실패(?:했|하였)지만\s*(?:지금은|이제는?|현재는)\s*(?:다시\s*)?"
    r"정상(?:적으로)?\s*(?:(?:동작|작동)합니다|입니다)[.!。！]?", re.I,
)
_UNSUPPORTED = re.compile(
    r"\b(?:not|never|cannot|unable|unverified|unconfirmed|incomplete|pending|aborted|cancelled|canceled)\b|"
    r"\b\w+n['’]t\b|\brolled back\b|아직|원복했|되돌렸|취소했|"
    r"미(?:확인|검증|수집|실행|수행|생성|등록|적용)|(?:는지|인지)\s*확인|(?:했|됐)다(?:고|는)|"
    r"(?:하지|되지)\s*(?:않|못)",
    re.I,
)
_SECOND_CLAUSE = re.compile(
    r"[,，:]|\b(?:but|however|nevertheless|although|whereas|because|and (?:then|later|also|i|we))\b|다만|하지만|반면",
    re.I,
)
_VAGUE = re.compile(
    r"(?:the\s+)?(?:i|we|it|this|that|these|those|thing|step|test|check|task|process|result|everything|"
    r"이것|그것|저것|작업|테스트|검사|단계|동작|정상\s*동작|결과|모두)", re.I,
)


def _direct_statement(text: str) -> str:
    sentence = text.strip()
    if (
        len(sentence) > 320 or _NON_STATEMENT.search(sentence) or _SECOND_CLAUSE.search(sentence)
        or _QUOTED.search(sentence) or _HYPOTHETICAL.search(sentence) or _UNSUPPORTED.search(sentence)
    ):
        return ""
    return sentence


def _subject(match: re.Match[str]) -> str:
    step = " ".join(match["step"].split())
    if _VAGUE.fullmatch(step):
        return ""
    scope = match.groupdict().get("scope")
    return f"{step} {' '.join(scope.split())}" if scope else step


def _outcome(sentence: str) -> tuple[str, str] | None:
    match = _KO_OUTCOME.fullmatch(sentence) or _EN_OUTCOME.fullmatch(sentence)
    if match is not None and (subject := _subject(match)):
        return subject, "success" if match["outcome"].casefold() in {"성공", "succeeded"} else "failure"
    return None


def step_outcome(text: str) -> tuple[str, str] | None:
    """Identify a named step's explicit success or failure, with its scope."""
    sentence = _direct_statement(text)
    if not sentence or _EN_CONFIRMATION.fullmatch(sentence):
        return None
    return _outcome(sentence)


def confirmed_step(text: str) -> str:
    """Return the named subject of a concrete successful or confirmed step."""
    sentence = _direct_statement(text)
    if not sentence or _FAILURE.search(sentence):
        return ""
    if assertion := _EN_CONFIRMATION.fullmatch(sentence):
        nested = _outcome(assertion["step"])
        return nested[0] if nested and nested[1] == "success" else _subject(assertion)
    if assertion := _KO_CONFIRMATION.fullmatch(sentence):
        return _subject(assertion)
    outcome = _outcome(sentence)
    return outcome[0] if outcome and outcome[1] == "success" else ""


def reports_step_failure(text: str) -> bool:
    """Recognize an asserted failed step instead of treating it as a success."""
    sentence = text.strip()
    return bool(_FAILURE.search(sentence) and not (
        _NON_STATEMENT.search(sentence) or _QUOTED.search(sentence) or _HYPOTHETICAL.search(sentence)
        or noncurrent_step_failure(sentence)
    ))


def noncurrent_step_failure(text: str) -> bool:
    """Recognize a complete sentence that denies or explicitly resolves a failure."""
    sentence = text.strip()
    if _NON_STATEMENT.search(sentence) or _QUOTED.search(sentence) or _HYPOTHETICAL.search(sentence):
        return False
    if match := _NONCURRENT_FAILURE.fullmatch(sentence):
        subject = next(fragment for fragment in match.groups() if fragment)
        return not (_SECOND_CLAUSE.search(subject) or _UNSUPPORTED.search(subject) or _FAILURE.search(subject))
    return False
