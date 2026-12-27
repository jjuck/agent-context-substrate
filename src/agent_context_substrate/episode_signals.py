"""Text signals for local episode recovery."""

from __future__ import annotations

import re


CORRECTION = re.compile(
    r"^(?:정정|수정할게|아니[,. ]|바로잡|(?:quick\s+)?correction\b|actually[, ]|instead\b|i meant\b)", re.I
)
SWITCH = re.compile(
    r"^(?:다른 작업|새로운? 주제|이제 |별개로|new (?:task|topic)|switch to|switching gears|separately|moving on)", re.I
)
SETTING_CONTEXT_CHANGE = re.compile(
    r"\b(?:switch(?:ed|ing)?|mov(?:ed|ing))\s+(?:(?:the )?(?:active |working )?(?:target|environment)\s+)?(?:from|to)\b|"
    r"\b(?:working|operating|running)\s+(?:now\s+)?(?:in|on)\b|"
    r"\b(?:for|in|on)\s+(?:the\s+)?(?:production|staging|(?:local|test|development) (?:environment|host|instance))\b|"
    r"(?:작업|실행|대상)\s*(?:환경|대상)(?:을|를|이|가)\s*.+(?:전환|옮겼|변경)", re.I,
)
STOP = re.compile(
    r"^(?:(?:이대로|그대로|(?:이|그) 상태로|지금(?:은)?|일단|잠깐|잠시)\s+|please\s+)?"
    r"(?:(?:작업|실행|진행)(?:을|를)\s+)?"
    r"(?:중단(?:해|하|$)|멈(?:춰|추(?:고|세요|죠|자))|기다(?:려|리(?:고|세요|죠|자))|"
    r"여기까지|보류(?:해|하|[.!\s]*$)|pause\b|hold (?:off|(?:this|the) (?:change|work|task))\b|"
    r"stop(?:\s+(?:here|now|for now|temporarily|until|(?:this|the current) (?:work|task))\b|[.!\s]*$)|"
    r"wait(?:\s+(?:here|until|while|for|a moment|please)\b|[.!\s]*$))", re.I
)
DECISION = re.compile(
    r"(?:결정|채택|선택)(?:했|합니|하기로)|기로\s*(?:했|합니|하죠|하자|합시다|할게|정했|결정)|"
    r"(?:으?로)\s*(?:정합니|정합시다|정할게|정했|바꿉니다)|^(?:decision\s*[:：]|결정\s*[:：])|"
    r"\b(?:we|i)\s+(?:have\s+)?(?:decided|chose|chosen|agreed to|settled on)\b", re.I
)
CHOICE_PREFIX = r"(?:(?:correction|actually)\s*[:，,]\s*|(?:for|in|if|once|when)\s+[^,]+,\s*)?(?:please\s+|let['’]s\s+)?"
KO_POLICY_VERB = r"(?:금지|유지|지원|허용|제외|포함|한정|제한|고정|설정|선택|저장|사용|통일|차단|(?:비)?활성화)"
USER_SETTING = re.compile(
    rf"^{CHOICE_PREFIX}(?:use|set|keep|retain|leave|exclude|include|limit|restrict|preserve)\s+\S|"
    rf"^{CHOICE_PREFIX}(?:go with|never|do not|don['’]t)\s+\S|"
    r"^(?:we|i)(?:\s+will|['’]ll)\s+(?:target|standardize on|use|keep|restrict|adopt|retain)\s+\S|"
    rf"^{CHOICE_PREFIX}(?:choose|select)\s+.+\b(?:as|over)\s+\S|"
    rf"^{CHOICE_PREFIX}(?:align|append|arrange|classify|count|cut|crop|group|format|normalize|order|place|position|"
    r"put|reject|save|sort|store|target)\s+.+\b(?:above|after|as|at|before|below|beside|by|in|into|on|only|over|"
    r"to|under|using|with)\s*\S*|"
    r"\bnormalize\s+\S+\s+to\s+\S|"
    r"\b(?:and|then)\s+(?:keep|leave|preserve)\s+.+?\s+(?:unchanged|untouched|where it is)\b|"
    r"\b(?:should|must)\s+(?!probably\b|perhaps\b|possibly\b)\w+\s+\S|"
    rf"(?:\S+으?로(?:만)?\s*{KO_POLICY_VERB}|(?:계속|항상|반드시)\s*{KO_POLICY_VERB}|"
    r"\S+로만\s*(?:받|보내|기록|처리)|기준(?:으?로)?\s*(?:삼|맞추|맞춥|유지)|"
    r"에(?:서)?\s*(?:고정|배치|빼))[가-힣]*|"
    r"[가-힣]+지\s*마(?:세요|십시오|요|\s|[.!]?$)", re.I
)
SCOPED_CONSTRAINT_KO = re.compile(
    r"(?:\S+(?:만|에서만)|\b(?:없이|아래|위|앞|뒤|옆|안|밖|기준(?:으?로)?|그대로|기존대로|동일한|같은)\b)\s*"
    r"[^.?!]*?(?:적용|재사용|보여|남겨|유지|두(?:고|세|시)|바뀌게|반환|표시|받아|받으|있어야|동작해야|[가-힣]+도록)", re.I
)
NORMATIVE_ENDING_KO = re.compile(r"(?:세요|십시오|해야\s*해요|[아어여해]야\s*(?:합니|해요|됩니)다?|두고요)[.!]?$", re.I)
RETENTION_REFERENCE = re.compile(r"\b(?:as before|as agreed|as previously)\b|(?:앞서|이전에|앞에서|기존에)\s*(?:정한|합의한|결정한)", re.I)
PRESERVATION_DIRECTIVE = re.compile(r"\b(?:keep|leave)\s+(.+?)\s+(?:unchanged|untouched)\b", re.I)
PRESERVATION_REPORT = re.compile(r"^(.+?)\s+(?:is|are|was|were|stays?|remains?)\s+(?:unchanged|untouched)[.!]?$", re.I)
CHANGE_START = re.compile(
    r"(?:^|\b(?:and|then)\s+)(?:please\s+)?"
    r"(?:adjust|change|correct|edit|fix|modify|move|regenerate|rename|replace|rewrite|update)\s+",
    re.I,
)
RESTATE_CHOICE = re.compile(r"\b(?:stays?|remains?)\s+(?:on|in|at|with|above|below|visible|hidden|unchanged)\b", re.I)
TENTATIVE_DECISION = re.compile(
    r"^(?:maybe|perhaps|possibly|i (?:think|suspect)|(?:i|we) (?:could|may|might|would)|"
    r"(?:i|we) should (?:consider|think about))\b|"
    r"^(?:if|unless|assuming|provided|once|when)\b.+\b(?:should|could|might|would)\b|"
    r"(?:하면|되면|했으면).*(?:어떨|좋겠|할 수 있|할 수도)|"
    r"(?:어떨까요|괜찮을까요|좋을까요|하는 게 나을까요)[.!?]?$|^(?:아마|혹시)\s", re.I
)
RETAIN = re.compile(
    r"^(?:(?:keep|retain|leave)\s+(?:the\s+)?(?P<keep>.+?)\s+(?:as before|unchanged|the same)|"
    r"(?:the\s+)?(?P<same>.+?)\s+(?:stays?|remains?)\s+(?:as before|unchanged|the same)|"
    r"(?P<ko>.+?)(?:\s+(?:앞서|앞에서|이전에|기존에)\s*(?:정한|합의한|결정한))?\s*"
    r"(?:그대로\s*(?:둡|두|유지|갑)|변경하지\s*않)).*[.!]?$", re.I
)
REASON = re.compile(r"이유|때문|because\b|reason\s*:|so that\b", re.I)
REPORT = re.compile(
    r"완료했|완료됐|구현했|적용했|수정했|통과했|반영했|해결했|마쳤|마무리했|"
    r"\b(?:done|completed|implemented|fixed|verified|finished)\b|\b(?:tests?|checks?|suite)\s+passed\b", re.I
)
UNVERIFIED = re.compile(
    r"미확인|미검증|미실행|미수행|미적용|아직|불확실|일부\s*만|미완료|남아\s*있|남았|대기\s*중|"
    r"지\s*(?:않|못)|못\s*했|안\s*(?:됐|되었|됩니다|되는|했)|(?:것[은이]?|건|게)\s*아(?:닙니|니)|"
    r"(?:[아어여]야|해야|돼야)\s*(?:합니|됩니|해요)|필요(?:합니|해요)|"
    r"\b(?:not|never|cannot|unable|partial(?:ly)?|incomplete|unverified|untouched|unstarted|pending|failed)\b|"
    r"\b(?:can['’]t|couldn['’]t|hasn['’]t|haven['’]t|hadn['’]t|didn['’]t|wasn['’]t|weren['’]t)\b|"
    r"remains? to|still (?:needs? to|open|outstanding)|\b(?:so far|yet to|only (?:tested|checked|verified))\b",
    re.I,
)
PROPOSAL = re.compile(
    r"제안|예정|하겠습니다|할게요|추천|\b(?:propose|suggest|recommend|plan to|will|would|could|should)\b", re.I
)
ACTION_LABEL = (
    r"next(?: steps?| actions?| tasks?)?|to\s*do|(?:remaining|outstanding|pending)(?: (?:work|checks|actions?|tasks?))?|"
    r"(?:still|left) to do|what remains|(?:후속|다음|남은) (?:단계|일|작업|검증|확인)|(?:아직\s+)?해야\s+할\s+(?:일|작업|것)"
)
ACTION = re.compile(
    rf"^(?:[-*]\s+)?(?:\*\*)?(?:(?:once|when|after)\s+[^,]+,\s+|(?:then|그러면)\s+)?"
    rf"(?:for\s+)?(?:the\s+)?(?:{ACTION_LABEL})(?:\*\*)?\s*"
    r"(?:[:：,-](?:\*\*)?\s*|(?:는|은)\s+|\s+is\s+(?:to\s+)?)(.*)$", re.I
)
ACTION_HEADING = re.compile(rf"^(?:{ACTION_LABEL})\s*[:：]?$", re.I)
REMAINING_HEADING = re.compile(r"^아직(?:도)?\s+.*(?:해야|필요한)")
ASSIGNED_NEXT = re.compile(
    r"^(?:next\s*,?\s*(?:i|we)\s+(?:need to|must|will)|the handoff is (?:to|for)|"
    r"the next (?:engineer|person|owner|maintainer|operator) (?:should|needs? to|will))\s+(.+)$", re.I
)
INVERTED_NEXT_KO = re.compile(r"^(.+?)(?:이|가)\s+다음\s+(?:작업|단계|확인)\s*(?:입니|예요|입니다)")
DELEGATE = re.compile(r"(?:^|[,;]\s*|\band\s+)(request|obtain|collect)\s+.+?\s+from\s+\S.*$", re.I)
NEXT_COMMITMENT = re.compile(
    r"^(?:(?:I|we)(?:['’]ll|\s+will)\s+.+?\s+(?:next|first)[.!]?$|"
    r"(?:next(?: time)?|first|then),\s*(?:I|we)(?:['’]ll|\s+will)\s+.+|"
    r"(?:다음(?:에는|으로는?|번에는)|이어서|계속해서|먼저|우선)\s+.+"
    r"(?:겠습니|할게|하겠|할\s*예정|[아어여해]야\s*(?:합니|해요|됩니)|"
    r"[가-힣]+\s*주(?:세요|십시오)|[가-힣]+\s*줘[.!]?$))", re.I
)
HANDOFF = re.compile(
    r"^(?:(?:once|when|after|as soon as)\s+[^,]+,\s+|"
    r"[^.!?]+\buntil\s+[^,]+,\s*then\s+)(?P<en>.+)$|"
    r"(?P<ko_gate>(?:작업을\s+)?재개할\s*때(?:는)?|재개\s*시(?:에는)?|"
    r"(?:승인|허가|권한|자료|응답|토큰)(?:이|가|을|를)?\s*"
    r"(?:오면|되면|나면|생기면|받으면|받은\s*(?:후|뒤)(?:에)?)|받는\s*즉시|"
    r"[^,.!?]+?\s+전달받은\s*(?:후|뒤)(?:에)?)\s+(?P<ko>.+)$", re.I
)
EN_WORK_VERB = (
    r"add|build|change|check|compare|complete|configure|copy|create|deploy|do|enable|fix|get|implement|install|make|"
    r"move|obtain|publish|read|remove|replace|request|rerun|retry|run|send|set|start|test|update|verify|write"
)
KO_WORK_VERB = r"(?:검사|검증|고치|대조|돌리|비교|시험|실행|설치|요청|제거|추가|확인|재개|재시작|배포|발송|전송|적용)"
DIRECT_COMMITMENT = re.compile(
    rf"^(?:i|we)(?:\s+will|['’]ll)\s+(?:{EN_WORK_VERB})\s+\S|"
    rf"\S+[을를]\s+.*{KO_WORK_VERB}(?:하겠|할게|해\s*보겠|겠습니)", re.I
)
HANDOFF_COMMITMENT = re.compile(rf"{KO_WORK_VERB}(?:합니|하겠|할게|해요|합시다|겠습니)")
OPTIONAL = re.compile(
    r"\b(?:if (?:you (?:want|prefer|would like)|needed|desired)|optional(?:ly)?|for example|e\.g\.)\b|"
    r"(?:원하시면|필요하면|예시[:：]|예를 들어)", re.I
)
TENTATIVE_ACTION = re.compile(
    r"^(?:maybe|perhaps|possibly|(?:we|i|you)\s+(?:could|might|may))\b|"
    r"\b(?:someday|some day|if that happens)\b|^(?:가능하면|시간이 되면|아마|언젠가)\s", re.I
)
DECLINED_ACTION = re.compile(r"^(?:do not|don['’]t|never)\b|지\s*않겠", re.I)
EXAMPLE = re.compile(
    r"^(?:(?:an?\s+)?(?:examples?|samples?|illustrations?|hypotheticals?)(?:\s+only)?|for example|"
    r"optional(?:\s+(?:ideas?|suggestions?|actions?))?|예시|예제|참고\s*예시|예를 들(?:면|어))\s*(?:[:：,]|$)", re.I
)
LIST_ITEM = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)(.+)$")
FENCE = re.compile(r"^(?:`{3,}|~{3,})")
SETTINGS_TABLE = re.compile(
    r"^\|\s*(?:setting|configuration|설정|구성)\s*\|\s*(?:applied(?: value| result)?|적용 (?:결과|값))\s*\|$",
    re.I,
)
TABLE_SEPARATOR = re.compile(r"^[\s:|-]+$")
USER_REPLY = re.compile(
    r"^<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>$", re.S
)
CONTINUATION = re.compile(
    r"^(?:(?:go ahead|continue|proceed)(?:[.!\s]*)|(?:계속(?:해| 진행해)?|진행해)(?:\s*줘|\s*주세요)?[.!\s]*)$",
    re.I,
)
CONFIRM = re.compile(
    r"^(?:작업(?:을)? 완료(?:했습니다)?|(?:작업 )?완료 확인(?:했습니다)?|정상 동작 확인했습니다|"
    r"해결됐어|해결됐습니다|확인 완료|confirmed (?:done|complete|fixed)|task complete|it works now)[.!\s]*$",
    re.I,
)
USER_CLOSE = re.compile(
    r"^(?:please\s+)?(?:mark|close)\s+(?:this|the)\s+(?:[\w-]+\s+){0,3}(?:task|ticket|work|request|issue)\s+(?:as\s+)?"
    r"(?:complete(?:d)?|done)[.!]?$|^(?:this|the|requested)\s+(?:[\w-]+\s+){0,3}"
    r"(?:task|ticket|work|request|change|update|fix|edit|setup|migration)\s+"
    r"(?:is|has been)\s+(?:complete(?:d)?|done|finished)[.!]?$|"
    r"(?:(?:이|지금|이번)\s*(?:[\w-]+\s+){0,3}(?:작업|요청|변경|건)|요청한\s*(?:작업|변경))\s*(?:은|는|이|을|를)?\s*"
    r"(?:완료(?:로)?\s*(?:(?:처리|표시)\s*해|닫아)\s*주(?:세요|십시오)|"
    r"(?:완료됐|완료했|끝났|마무리됐)(?:습니다|어요|어|다))[.!]?$", re.I
)
USER_ACCEPTANCE = re.compile(r"^(?:looks good|i (?:checked|verified|confirmed) .+),?\s+close\s+(?:this|the)\s+\S.+[.!]?$", re.I)
CONDITIONAL_CLOSURE = re.compile(r"\b(?:if|unless|once|when)\b|(?:되|하|됐으|했으|나|보)면\b", re.I)
HISTORICAL_RESULT = re.compile(
    r"(?:\b(?:previous|prior|earlier|last (?:ticket|task|week|time)|yesterday)\b|지난(?:번|주)|이전에?\s|어제)"
    r".*(?:\b(?:completed?|done|finished|confirmed|verified)\b|완료|끝났|확인했)", re.I
)
REFERENCE_ONLY = re.compile(
    r"작업(?:을)?\s*요청(?:하는|한)\s*(?:건|것은|게)\s*아(?:니|닙)|설명만\s*(?:부탁|해)|"
    r"\b(?:haven't asked|not asking|didn't ask)\s+(?:anyone\s+)?to\b|"
    r"(?:개념|용어)만\s*(?:확인|묻)|\b(?:i['’]m asking about the (?:word|term)|for reference only|just (?:asking|curious)|"
    r"no work (?:has been|is) (?:requested|agreed))\b", re.I
)
OUT_OF_SCOPE = re.compile(
    r"\b(?:no effect on|unrelated (?:to|ticket)|separate (?:request|ticket))\b|"
    r"(?:다른|별도)\s*(?:요청|티켓)에\s*(?:적었|남겼|기록했)", re.I
)
HOLD_ACK = re.compile(r"^(?:ok(?:ay)?|agreed|understood|알겠어요|좋습니다|동의합니다)[.!\s]*$", re.I)
ACK_PHRASE = (
    r"ok(?:ay)?|got it|understood|noted|(?:many )?thanks|thank you|"
    r"알겠(?:어요|습니다|어)|잘 알겠습니다|이해했(?:어요|습니다)|감사합니다|고마워(?:요)?"
)
ACKNOWLEDGMENT = re.compile(rf"(?:{ACK_PHRASE})(?:,\s*(?:{ACK_PHRASE}))*[.!。！\s]*", re.I)
UNKNOWN_EVIDENCE = re.compile(
    r"\b(?:state unknown|was a guess|might have been describing|doesn['’]t say whether)\b|"
    r"\b(?:note|record|row|capture|excerpt|wording)\b.+\b(?:cannot determine|can't determine|does not establish)\b|"
    r"(?:기록|메모|자료|정보|근거|문서|발췌|로그|캡처).+(?:(?:판정|판별|단정)할\s*수\s*없|확인되지\s*않았)|"
    r"(?:이 대화에|근거|원본).{0,32}정보가\s*없", re.I
)
ACTION_REQUEST = re.compile(
    rf"^(?:(?:next|now)[,\s]+)?(?:(?:can|could|will|would) you |please\s+|let['’]s\s+)?(?:{EN_WORK_VERB})\s+\S|"
    r"[가-힣]+\s*(?:주(?:세요|십시오|실래|시겠|겠)|줘)[.!?]?$|(?:부탁드립니다|합시다|해요)[.!?]?$", re.I
)
BLOCK = re.compile(
    r"중단했|중단됐|진행할 수 없|진행 불가|진행이\s*어렵|막혔|막혀\s*있|멈춰\s*주|(?:승인|허가|권한)\s*(?:을|를)?\s*대기\s*중|"
    r"(?:승인|허가)\s*전입니|(?:권한|라이선스)(?:이|가)?\s*(?:아직\s*)?없|"
    r"(?:연결|접근)할\s*수\s*없|(?:파일|자료|샘플)(?:을|를)?\s*못\s*받|"
    r"(?:수정|작업|진행)(?:도|을|은)?\s*보류해|"
    r"\bblocked\b|cannot proceed|unable to proceed|(?:waiting|held up|on hold)\s+(?:on|for|until|pending)\s+"
    r"[^.!?]*(?:approval|permission|access|sign[ -]?off|authorization|credentials|token)|"
    r"\b(?:need|await|require)\b[^.!?]*\b(?:approval|permission|sign[ -]?off|go-ahead|authorization)\s+before\b|"
    r"\b(?:can't|cannot|unable to) .+?\b(?:while|until)\b.+?\b(?:unavailable|missing)\b", re.I
)
NOT_BLOCKED = re.compile(r"\b(?:not|no longer)\s+blocked\b|막히지\s*않|계속\s*진행할\s*수\s*있", re.I)
HYPOTHETICAL_BLOCK = re.compile(r"^(?:if|suppose|imagine|what if)\b|\b(?:might|could|may) be blocked\b", re.I)
BLOCKER_RESOLVED = re.compile(
    r"\b(?:no longer blocked|(?:approval|permission|access) (?:was|has been) granted|(?:i|we) now have access)\b|"
    r"(?:승인|권한)(?:\s*을)?\s*받았|(?:작업|진행)\s*(?:을)?\s*재개했", re.I
)
NO_ACTION = {
    "none", "nothing", "nothing to do", "no further work", "no next steps", "n/a",
    "없음", "없습니다", "불필요", "필요 없음", "추가 작업 없음",
}


def unquoted_lines(text):
    """Skip block quotes and code, retaining fence boundaries as section breaks."""
    fence = None
    for line in text.splitlines():
        line = line.strip()
        if marker := FENCE.match(line):
            marker = marker[0]
            if fence is None:
                fence = marker
                yield None
            elif marker.startswith(fence) and line == marker:
                fence = None
                yield None
        elif fence is None and not line.startswith(">"):
            yield line


def is_blocked(sentence):
    return not sentence.endswith(("?", "？")) and BLOCK.search(sentence) and not (
        NOT_BLOCKED.search(sentence) or HYPOTHETICAL_BLOCK.search(sentence) or OPTIONAL.search(sentence)
    )


def is_interruption(sentence):
    return not sentence.endswith(("?", "？")) and bool(STOP.search(sentence) or is_blocked(sentence))


def is_confirmed(sentence):
    if (UNVERIFIED.search(sentence) or CONDITIONAL_CLOSURE.search(sentence)
            or HISTORICAL_RESULT.search(sentence) or sentence.endswith(("?", "？"))):
        return False
    return bool(CONFIRM.fullmatch(sentence) or USER_CLOSE.search(sentence) or USER_ACCEPTANCE.search(sentence))


def real_action(text):
    return (
        text.strip().casefold().rstrip(".!") not in NO_ACTION
        and not OPTIONAL.search(text)
        and not TENTATIVE_ACTION.search(text)
        and not DECLINED_ACTION.search(text)
        and not text.endswith(("?", "？"))
    )


def explicit_action(sentence):
    if action := ACTION.match(sentence):
        return action[1] if action[1] and real_action(action[1]) else None
    if not real_action(sentence):
        return None
    if assignment := ASSIGNED_NEXT.match(sentence) or INVERTED_NEXT_KO.match(sentence):
        return assignment[1]
    if NEXT_COMMITMENT.search(sentence):
        return sentence
    if handoff := HANDOFF.search(sentence):
        work = handoff["en"] or handoff["ko"]
        if real_action(work) and (
            ACTION_REQUEST.search(work) or DIRECT_COMMITMENT.search(work) or HANDOFF_COMMITMENT.search(work)
        ):
            return handoff[0]
    if DIRECT_COMMITMENT.search(sentence) and not CONDITIONAL_CLOSURE.search(sentence):
        return sentence
    return None
