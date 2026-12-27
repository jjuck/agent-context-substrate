"""Bounded extracts for searching individual requests in a finalized packet."""
from __future__ import annotations

from collections import deque
import re

from .episode_recovery import _user_choices, _verification, segments
from .llm_runtime import LLMInputSafetyOptions, sanitize_llm_text
from .models import MicroSummary, RawSessionReference
from .session_bundle import SessionBundle


_SAFETY = LLMInputSafetyOptions()
_IMPORTANT = re.compile(
    r"\d|결정|선택|적용|변경|제외|허용|제한|보류|검증|미확인|실패|다음|남은|우선|이유|때문|않았|아직|"
    r"\b(?:chose|decided|because|instead|enabled|disabled|fixed|passed|failed|pending|unverified|next|remaining)\b",
    re.I,
)
_CONSTRAINT = re.compile(
    r"차단|금지|필수|제약|불가|해야|조건|허용|승인|보류|제외|중단|롤백|복구|미검증|"
    r"\b(?:must|blocked|requires?|unless|only if|rollback|unverified|disabled)\b", re.I,
)
_FENCE = re.compile(r"^(?:\x60{3,}|~{3,})")
_TABLE_RULE = re.compile(r"^[|:\s-]+$")
_LINK = re.compile(r"!?\[([^\]]+)\]\([^)]*\)")
_LIMIT = 1800


def _clean(text: str) -> str:
    return " ".join(sanitize_llm_text(_LINK.sub(r"\1", text), safety=_SAFETY).split())


def _lines(text: str):
    """Keep table column meanings, headings and negative qualifications together."""
    fenced = False
    heading = header = ""
    for raw in text.splitlines():
        line = raw.strip()
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced or not line:
            continue
        if re.match(r"^#{1,6}\s", line):
            heading = _clean(line.lstrip("# "))[:70]
            header = ""
            continue
        if line.startswith("|") and line.endswith("|"):
            if _TABLE_RULE.fullmatch(line):
                continue
            if not header:
                header = _clean(line)[:120]
                continue
        else:
            header = ""
        line = _clean(line.replace("**", "").lstrip("- "))
        if not line:
            continue
        for sentence in ([line] if header else re.split(r"(?<=[.!?。])\s+", line)):
            if len(sentence) <= _LIMIT:
                context = f"{header} {sentence}" if header else sentence
                yield sentence, f"{heading} — {context}" if heading else context


def summarize_turns(bundle: SessionBundle, packet_id: str) -> list[MicroSummary]:
    # Duplicate source IDs cannot identify an extract unambiguously.
    if len({m.id for m in bundle.messages}) != len(bundle.messages):
        return []
    turns = deque(maxlen=48)
    previous_saved = False
    for boundary, rows in segments(m.to_dict() for m in bundle.messages):
        if boundary == "correction" and previous_saved:
            turns.pop()
        previous_saved = False
        requests = [r for r in rows if r["role"] == "user" and not _user_choices(r)]
        if not requests:
            continue
        request = requests[-1]
        candidates = []
        for row in rows:
            if row["role"] == "user":
                for choice in _user_choices(row):
                    candidates.append((0, row["id"], _clean(choice)[:360]))
            elif row["role"] == "tool":
                result = _verification(row)
                if result:
                    candidates.append((3, row["id"], f"Tool check: {result}"))
            elif row.get("phase") != "commentary":
                for i, (body, line) in enumerate(_lines(row["content"])):
                    if _CONSTRAINT.search(body) or (body.startswith("|") and "`" in body):
                        priority = 1
                    else:
                        priority = 2 if _IMPORTANT.search(body) else 3 if i == 0 else 4
                    candidates.append((priority, row["id"], line))
        # Prefer compact, recent statements within a tier, then restore source
        # order. Keep long conditions intact when they fit the same budget.
        selected = {}
        used = 0
        for i in sorted(range(len(candidates)), key=lambda idx: (candidates[idx][0], len(candidates[idx][2]) > 400, -idx)):
            _, mid, line = candidates[i]
            cost = len(line) + len(str(mid)) + 4
            if line and line not in selected and used + cost <= _LIMIT:
                selected[line] = (i, mid)
                used += cost
        if not selected:
            continue
        details = sorted((idx, mid, text) for text, (idx, mid) in selected.items())
        ids = list(dict.fromkeys([request["id"], *(mid for _, mid, _ in details)]))
        title = _clean(request["content"])[:220]
        # A session end can be many turns later. Preserve an unknown clock
        # rather than making this extract override a dated claim elsewhere.
        stamp = rows[-1].get("timestamp")
        pointer = RawSessionReference(
            session_id=bundle.session_id, message_ids=ids, source=bundle.source,
            started_at=request.get("timestamp"), ended_at=str(stamp) if stamp else None, title=title,
        )
        previous_saved = True
        turns.append(MicroSummary(
            micro_id=f"{packet_id}-turn-{request['id']}", session_id=bundle.session_id,
            message_ids=ids, request=title, provenance=pointer,
            summary="\n".join(f"[{mid}] {line}" for _, mid, line in details),
            why_it_matters="Selected statements from this request. Check the referenced messages for context.",
        ))
    return list(turns)
