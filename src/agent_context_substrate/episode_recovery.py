"""Local, evidence-bound recovery projections over existing raw session exports."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from . import episode_signals as signals
from .artifact_archive import archive_path_for, read_artifact_text
from .evidence import build_micro_evidence_bundle
from .llm_runtime import LLMInputSafetyOptions, sanitize_llm_text
from .long_conversation import cached_notes
from .models import RawSessionReference, UnitSummaryV2
from .observed_step import confirmed_step, noncurrent_step_failure, reports_step_failure
from .paths import HarnessPaths
from .safe_paths import is_safe_project_artifact_path, safe_child_path
from .setting_revisions import (
    confirmed_assignment, failed_assignment, is_historical_setting_mention, parse_setting_assignment,
)
from .verification_evidence import verification_result as _verification
from .wiki_evidence import is_talk
from .withdrawals import withdrawn_sources

VERSION = "episode-extract-v9"


class NoUsableMessages(ValueError):
    """A conversation contained only injected context or no recoverable text."""


SAFETY = LLMInputSafetyOptions()


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _clean(text):
    return " ".join(sanitize_llm_text(str(text), safety=SAFETY).split())[:320]


def _user_choices(row):
    if row["role"] != "user" or row.get("authenticated_user_reply") is not True:
        return []
    match = signals.USER_REPLY.fullmatch(row["content"].strip())
    if not match:
        return []
    try:
        answers = json.loads(match[1])
    except (ValueError, RecursionError):
        return []
    if not isinstance(answers, list):
        return []
    return [
        f"{_clean(item['question'])[:100].rstrip()} {item['answer'].strip()}"
        for item in answers
        if isinstance(item, dict)
        and isinstance(item.get("question"), str)
        and item["question"].strip()
        and isinstance(item.get("answer"), str)
        and item["answer"].strip()
    ]


def _sentences(text):
    return re.split(r"(?<=[.!?。！？])\s+", text)


def _user_prose(text):
    for line in signals.unquoted_lines(text):
        if line:
            yield from _sentences(line)


def _user_decision(sentence, *, correction=False):
    if (sentence.endswith(("?", "？")) or signals.RETENTION_REFERENCE.search(sentence)
            or signals.OPTIONAL.search(sentence) or signals.TENTATIVE_DECISION.search(sentence)
            or is_historical_setting_mention(sentence)):
        return False
    if signals.CONTINUATION.fullmatch(sentence) or signals.REFERENCE_ONLY.search(sentence):
        return False
    if signals.DECISION.search(sentence) or signals.USER_SETTING.search(sentence) or (
        signals.SCOPED_CONSTRAINT_KO.search(sentence)
        and (signals.ACTION_REQUEST.search(sentence) or signals.NORMATIVE_ENDING_KO.search(sentence))
    ):
        return True
    if not correction or signals.UNVERIFIED.search(sentence) or signals.STOP.search(sentence):
        return False
    return bool(signals.RESTATE_CHOICE.search(sentence) or re.search(
        r"^(?:quick\s+)?correction\s*[:：]\s*\S|(?:으?로)\s*(?:바꿔|변경해)", sentence, re.I
    ))


def _scope_aside(sentences):
    return bool(sentences) and all(
        signals.OUT_OF_SCOPE.search(sentence) and not signals.ACTION_REQUEST.search(sentence)
        and not _user_decision(sentence)
        for sentence in sentences
    )


def _acknowledgment_only(sentences):
    return bool(sentences) and all(signals.ACKNOWLEDGMENT.fullmatch(sentence) for sentence in sentences)


def _hold_acknowledgment(sentences, rows):
    if not sentences or not all(signals.is_interruption(sentence) or signals.HOLD_ACK.fullmatch(sentence)
                                for sentence in sentences):
        return False
    last_assistant = next((row for row in reversed(rows)
                           if row["role"] == "assistant" and row.get("phase") != "commentary"), None)
    return last_assistant is not None and any(
        signals.is_blocked(sentence) for sentence in _sentences(last_assistant["content"].strip())
    )


def _artifact_subject(text):
    words = tuple(re.findall(r"\w+(?:[./-]\w+)*", text.casefold()))
    return words[1:] if words[:1] in {("a",), ("an",), ("the",)} else words


def _preservation_status(sentence, items):
    """True for required preservation, False for an explicit change left undone."""
    if not (report := signals.PRESERVATION_REPORT.fullmatch(sentence)):
        return None
    subject = _artifact_subject(report[1])
    if not subject:
        return None
    preserve = False
    for item in items:
        if item["basis"] != "user":
            continue
        if item["kind"] == "request":
            for clause in _user_prose(item["text"]):
                if any(_artifact_subject(clause[target.end():])[:len(subject)] == subject
                       for target in signals.CHANGE_START.finditer(clause)):
                    return False
        elif item["kind"] == "decision" and (directive := signals.PRESERVATION_DIRECTIVE.search(item["text"])):
            expected = _artifact_subject(directive[1])
            # A bare category can include the narrower subject named in the report.
            # A qualified subject must match as a whole, retaining every qualifier.
            preserve |= expected == subject or (len(expected) == 1 and subject[-1:] == expected)
    return True if preserve else None


def _assistant_parts(text):
    """Separate stated follow-up, settings, and prose before assigning work state."""
    action_section = action_list_started = example_section = settings_table = False
    for line in signals.unquoted_lines(text):
        if line is None or not line:
            settings_table = False
            if line is None or action_list_started:
                action_section = action_list_started = False
            continue
        heading = line.startswith("#") or (line.startswith("**") and line.endswith("**"))
        line = line.lstrip("#").strip().strip("*").strip()
        if signals.EXAMPLE.match(line):
            example_section = heading or line.endswith((":", "："))
            action_section = action_list_started = False
            continue
        if heading:
            example_section = action_section = action_list_started = False
        if example_section:
            continue
        if signals.SETTINGS_TABLE.fullmatch(line):
            settings_table = True
            continue
        if settings_table and line.startswith("|") and line.endswith("|"):
            if not signals.TABLE_SEPARATOR.fullmatch(line):
                yield "setting", line
            continue
        settings_table = False
        if (action := signals.ACTION.match(line)) or signals.ACTION_HEADING.fullmatch(line) or (
            heading and signals.REMAINING_HEADING.match(line)
        ):
            action_section = not (action and action[1])
            action_list_started = False
            if action and action[1] and signals.real_action(action[1]):
                yield "action", action[1]
            continue
        if action_section:
            bullet = signals.LIST_ITEM.match(line)
            action_text = bullet[1] if bullet else line
            action_section = action_list_started = bool(bullet)
            if signals.real_action(action_text):
                yield "action", action_text
            continue
        for sentence in _sentences(line):
            if signals.REFERENCE_ONLY.search(sentence) or sentence.startswith(("\"", "'", "`")):
                continue
            if action := signals.explicit_action(sentence):
                if signals.is_blocked(sentence):
                    yield "prose", sentence
                yield "action", action
            else:
                yield "prose", sentence


def segments(messages):
    """Stable left-to-right segmentation. A result stays with the turn that produced it."""
    group, boundary, size = [], "start", 0
    seen = set()
    for row in messages:
        role = row["role"]
        text = str(row.get("content") or "").strip()
        choices = _user_choices(row) if text else []
        if (
            role not in ("user", "assistant", "tool")
            or not text
            or (role != "tool" and not choices and not is_talk(role, text))
        ):
            continue
        if row["id"] in seen:
            raise ValueError("ambiguous source message ID")
        seen.add(row["id"])
        reason = None
        neutral_ack = False
        if role == "user" and not choices:
            user_prose = list(_user_prose(text))
            neutral_ack = _acknowledgment_only(user_prose)
            if neutral_ack or _scope_aside(user_prose) or _hold_acknowledgment(user_prose, group):
                pass
            elif any(signals.CORRECTION.search(sentence) for sentence in user_prose):
                reason = "correction"
            elif any(signals.is_interruption(sentence) for sentence in user_prose):
                reason = "interruption"
            elif signals.SWITCH.search(text):
                reason = "goal"
            elif any(_verification(m) for m in group):
                reason = "verification"
            elif any(m["role"] == "assistant" for m in group):
                reason = "turn"
        if group and (reason or (role == "user" and not choices and not neutral_ack and size + len(text) > 24000)):
            yield boundary, group
            group, boundary, size = [], reason or "length", 0
        group.append(row)
        size += len(text)
    if group:
        yield boundary, group


def _extract(rows, notes):
    items = []

    def add(kind, text, ids, basis):
        clean = _clean(text)
        if clean:
            items.append({"kind": kind, "text": clean, "message_ids": ids, "basis": basis})

    state, proof = "unknown", []
    report_id = pass_id = None
    setting = None
    questions, pending, delegated = [], [], []
    uncertain = interrupted = reference_only = dependency = False
    terminal_row = next((row for row in reversed(rows) if row["role"] != "user"
                         or not _acknowledgment_only(list(_user_prose(row["content"])))), None)
    for row in rows:
        mid, role, text = row["id"], row["role"], row["content"].strip()
        if role == "user":
            choices = _user_choices(row)
            setting = parse_setting_assignment(text) if not choices else None
            sentences = list(_user_prose(text)) if not choices else []
            if _acknowledgment_only(sentences) or _scope_aside(sentences):
                continue
            substantive = [sentence for sentence in sentences
                           if not (signals.REFERENCE_ONLY.search(sentence) or signals.HISTORICAL_RESULT.search(sentence))]
            confirmations = [sentence for sentence in substantive if signals.is_confirmed(sentence)]
            corrected = any(signals.CORRECTION.search(sentence) for sentence in substantive)
            fresh_requests = [sentence for sentence in substantive if sentence not in confirmations and (
                signals.ACTION_REQUEST.search(sentence) or signals.USER_SETTING.search(sentence) and _user_decision(sentence)
            )]
            current_actions = [action for sentence in substantive if (action := signals.explicit_action(sentence))]
            delegated.extend((match[0].lstrip(",; ").removeprefix("and "), mid) for sentence in substantive
                             if not sentence.endswith(("?", "？")) and (match := signals.DELEGATE.search(sentence)))
            user_is_asking = any(sentence.endswith(("?", "？")) for sentence in substantive)
            reference_only = any(signals.REFERENCE_ONLY.search(sentence) for sentence in sentences)
            user_has_request = any(not signals.ACTION.match(sentence) for sentence in substantive) and not reference_only and (
                not user_is_asking
                or any(signals.ACTION_REQUEST.search(sentence) or _user_decision(sentence) for sentence in substantive)
            )
            if choices:
                state, proof = "active", [mid]
                for choice in choices:
                    add("decision", choice, [mid], "user")
            elif any(signals.is_interruption(sentence) for sentence in substantive):
                proof = [*proof, mid] if state == "blocked" and dependency else [mid]
                state = "blocked"
                interrupted = True
                for sentence in substantive:
                    if signals.is_interruption(sentence):
                        add("interruption", sentence, [mid], "user")
            elif confirmations:
                has_remaining_work = fresh_requests or current_actions or any(
                    signals.UNVERIFIED.search(sentence) for sentence in substantive
                )
                state, proof = ("active" if has_remaining_work else "completed"), [mid]
                uncertain, interrupted, dependency = bool(has_remaining_work), False, False
                pending.clear()
                questions.clear()
                for sentence in confirmations:
                    add("result", sentence, [mid], "user")
            elif any(signals.UNKNOWN_EVIDENCE.search(sentence) for sentence in sentences):
                state, proof = "unknown", [mid]
            elif reference_only:
                state, proof = "unknown", []
            elif (user_has_request or current_actions) and not interrupted:
                state, proof = "active", [mid]
            if state != "completed" and not choices:
                if fresh_requests and confirmations:
                    add("request", " ".join(fresh_requests), [mid], "user")
                elif (user_has_request or user_is_asking) and not confirmations:
                    add("request", text, [mid], "user")
                for sentence in substantive:
                    if _user_decision(sentence, correction=corrected):
                        add("decision", sentence, [mid], "user")
                questions.extend((sentence, mid) for sentence in substantive if sentence.endswith(("?", "？")))
                pending.extend((action, mid) for action in current_actions)
            report_id = pass_id = None
        elif role == "tool":
            outcome = _verification(row)
            if outcome == "failed":
                add("failure", "Tool reported a failure", [mid], "tool")
                state, proof = "blocked", [mid]
                pass_id = report_id = None
            elif outcome == "passed":
                add("verified", "Tool reported passing checks", [mid], "tool")
                pass_id = mid
                if not interrupted and (state == "active" or (state == "blocked" and not dependency)):
                    state, proof = "active", [mid]
        else:
            if row.get("phase") == "commentary":
                if row is terminal_row and state in {"active", "blocked"}:
                    pending.extend((sentence, mid) for kind, sentence in _assistant_parts(text) if kind == "action")
                continue
            if not signals.PROPOSAL.search(text[:140]) and not signals.UNVERIFIED.search(text[:140]) and not text.endswith("?"):
                questions.clear()
            # Record the agent's actual report without treating it as tool
            # verification or using it to mark the entire task complete.
            if setting and confirmed_assignment(text, setting):
                add("result", text, [mid], "assistant")
                continue
            if setting and failed_assignment(text, setting):
                # Keep the trailing failure clause after masking the whole report.
                add("unverified", sanitize_llm_text(text, safety=SAFETY)[-320:], [mid], "assistant")
                uncertain = True
                report_id = None
                if state in {"active", "completed"}:
                    state, proof = "active", [mid]
                continue
            for kind, sentence in _assistant_parts(text):
                if kind == "setting":
                    add("decision", sentence, [mid], "assistant")
                    continue
                if kind == "action":
                    pending.append((sentence, mid))
                    continue
                optional = signals.OPTIONAL.search(sentence) or sentence.endswith(("?", "？"))
                preservation = _preservation_status(sentence, items)
                unresolved = preservation is False or (preservation is not True and (
                    (signals.UNVERIFIED.search(sentence) and not noncurrent_step_failure(sentence))
                    or reports_step_failure(sentence)
                ))
                proposed = signals.PROPOSAL.search(sentence)
                if signals.is_blocked(sentence) and not optional:
                    add("unverified", sentence, [mid], "assistant")
                    state, proof = "blocked", [mid]
                    uncertain = dependency = True
                elif signals.BLOCKER_RESOLVED.search(sentence) and not unresolved and not optional:
                    add("result", sentence, [mid], "assistant")
                    if state == "blocked" and dependency and not interrupted:
                        state, proof = "active", [mid]
                        dependency = False
                elif optional:
                    add("proposal", sentence, [mid], "assistant")
                elif signals.UNKNOWN_EVIDENCE.search(sentence) and state != "completed" and not pending:
                    add("unverified", sentence, [mid], "assistant")
                    state, proof = "unknown", [mid]
                    uncertain = True
                elif unresolved:
                    add("unverified", sentence, [mid], "assistant")
                    if state in {"active", "completed"}:
                        state, proof = "active", [mid]
                    uncertain = True
                elif proposed:
                    add("proposal", sentence, [mid], "assistant")
                elif signals.REPORT.search(sentence):
                    report_id = mid
                    add("result", sentence, [mid], "assistant")
                elif confirmed_step(sentence):
                    # A named step is useful progress, but not proof that the entire task finished.
                    add("result", sentence, [mid], "assistant")
                if signals.DECISION.search(sentence) and not (optional or unresolved or proposed):
                    add("decision", sentence, [mid], "assistant")
                    if signals.REASON.search(sentence):
                        add("reason", sentence, [mid], "assistant")
    pending = [(text, mid) for text, mid in pending if signals.real_action(text)]
    if state == "blocked" and not pending:
        pending = [(text, mid) for text, mid in delegated if signals.real_action(text)]
    if pending and (state in {"active", "completed"} or (state == "blocked" and not dependency and not interrupted)):
        state, proof = "active", [pending[-1][1]]
    answered_with_decision = state == "unknown" and not reference_only and any(
        item["kind"] == "decision" and item["basis"] == "assistant" for item in items
    )
    if (
        pass_id is not None
        and report_id is not None
        and not uncertain
        and not pending
        and not questions
        and (state == "active" or answered_with_decision)
        and any(r["role"] == "user" for r in rows)
        and not any(i["kind"] == "interruption" for i in items)
    ):
        state, proof = "completed", [pass_id, report_id]
    if state != "completed":
        for text, mid in pending:
            add("next", text, [mid], "explicit")
        for text, mid in questions:
            add("question", text, [mid], "user")
    for note in notes:
        if note["kind"] in {"decision", "result", "fact"} or (note["kind"] == "next" and state != "completed"):
            add(note["kind"], note["text"], note["message_ids"], "summary")
    # Keep bounded, independently expandable entries even for verbose agent turns.
    by_kind = {}
    for item in items:
        by_kind.setdefault(item["kind"], []).append(item)
    if decisions := by_kind.get("decision"):
        user_decisions = [item for item in decisions if item["basis"] == "user"][-6:]
        other_decisions = [item for item in decisions if item["basis"] != "user"][-6:]
        by_kind["decision"] = [*user_decisions, *other_decisions][:6]
    return {
        "state": state,
        "state_evidence": proof,
        "items": [item for values in by_kind.values() for item in values[-6:]],
    }


def _decision_terms(text):
    tokens = re.findall(r"[a-z0-9]+|[가-힣]+", text.casefold())
    ignored = {"the", "for", "and", "a", "an", "to", "use", "set", "keep", "retain", "same"}
    return {
        re.sub(r"(?<=[가-힣])[은는을를이가]$", "", token) if len(token) > 2 else token
        for token in tokens
        if len(token) > 1 and token not in ignored
    }


def _retained_user_decisions(groups, episodes):
    """Resolve an explicit keep instruction to one earlier, authored decision."""
    candidates, retained, history = [], [], []
    for (boundary, rows), episode in zip(groups, episodes):
        if boundary == "goal":
            history.extend(retained)
            candidates, retained = [], []
        if boundary == "correction":
            sentences = list(_user_prose(rows[0]["content"])) if not episode["withdrawn"] else []
            changed_terms = set().union(*(
                _decision_terms(sentence) for sentence in sentences if _user_decision(sentence, correction=True)
            ))
            retained = []
            for sentence in sentences:
                if not (match := signals.RETAIN.match(sentence)) or sentence.endswith(("?", "？")):
                    continue
                terms = _decision_terms(next(group for group in match.groups() if group))
                if terms & changed_terms:
                    continue
                matches = [candidate for candidate in candidates if terms & _decision_terms(candidate["text"])]
                if len(matches) == 1 and matches[0] not in retained:
                    retained.append(matches[0])
            candidates = list(retained)
        if episode["withdrawn"]:
            continue
        for row in rows:
            if row["role"] != "user":
                continue
            parts = _user_choices(row) or [
                sentence for sentence in _user_prose(row["content"])
                if _user_decision(sentence, correction=boundary == "correction")
            ]
            candidates.extend(
                {"text": _clean(text), "message_ids": [row["id"]], "episodes": [episode["id"]]} for text in parts
            )
    return [*history, *retained]


def _session_state(groups, episodes):
    """An action to resolve a blocker does not itself resolve the blocker."""
    state, evidence = "unknown", []
    for (boundary, rows), episode in zip(groups, episodes):
        summary = episode["summary"]
        if state == "blocked" and boundary in {"turn", "verification"} and summary["state"] == "active":
            user_prose = [
                sentence for row in rows if row["role"] == "user" for sentence in _user_prose(row["content"])
            ]
            restored = any(item["kind"] == "result" and signals.BLOCKER_RESOLVED.search(item["text"])
                           for item in summary["items"])
            contingent = any(item["kind"] == "next" and signals.HANDOFF.search(item["text"])
                             for item in summary["items"])
            if not restored and (contingent or user_prose and all(signals.explicit_action(s) for s in user_prose)):
                continue
        state, evidence = summary["state"], summary["state_evidence"]
    return state, evidence


def ledger_stamp(paths, session_id):
    removed = withdrawn_sources(paths).get(session_id)
    return _hash(removed.stamp_payload()) if removed else "none"


def outdated(root, brief, *, retired=None):
    """A legacy aggregate has no way to prove it incorporated a withdrawal."""
    stamp = (brief.get("episode_recovery") or {}).get("ledger_stamp")
    if retired is None:
        retired = withdrawn_sources(HarnessPaths(project_root=root))
    source = retired.get(brief.get("session_id"))
    return (stamp or "none") != (_hash(source.stamp_payload()) if source else "none")


def _raw(paths, artifacts, session_id):
    path = Path(artifacts.get("raw_export_path") or "")
    actual = path if path.is_file() else archive_path_for(path)
    if not is_safe_project_artifact_path(actual, paths.project_root, "data", "exports"):
        raise ValueError("raw export outside project")
    bundle = json.loads(read_artifact_text(path))
    if bundle["session"]["id"] != session_id:
        raise ValueError("raw session mismatch")
    return bundle


def _notes(paths, raw, unit):
    session = raw["session"]["id"]
    path = safe_child_path(paths.cache_dir / "conversation_notes", session, ".json")
    notes = []
    if path.is_file() and is_safe_project_artifact_path(path, paths.project_root, "data", "cache"):
        evidence = build_micro_evidence_bundle(raw_bundle=raw, micro_id=f"{session}-micro-1")
        notes = cached_notes(evidence, path, SAFETY)
    if unit and unit.session_id == session:
        for decision in unit.decisions:
            if decision.evidence_message_ids:
                notes.append({"text": decision.text, "kind": "decision", "message_ids": decision.evidence_message_ids})
        micro = safe_child_path(paths.exports_dir / "summaries", session, "-micro-v2.json")
        if micro.is_file() and is_safe_project_artifact_path(micro, paths.project_root, "data", "exports", "summaries"):
            try:
                obj = json.loads(micro.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return notes
            if not isinstance(obj, dict):
                return notes
            if obj.get("session_id") == session:
                for action in obj.get("action_items", []):
                    if action.get("text") in unit.next_actions and action.get("evidence_message_ids"):
                        notes.append(
                            {"kind": "next", "text": action["text"], "message_ids": action["evidence_message_ids"]}
                        )
    return notes


def build_episodes(paths: HarnessPaths, raw: dict, unit: UnitSummaryV2 | None = None, previous=None):
    header = raw["session"]
    session = header["id"]
    source = header["source"]
    groups = list(segments(raw["messages"]))
    note_ids = {row["id"] for _, rows in groups for row in rows if row.get("phase") != "commentary"}
    notes = [note for note in _notes(paths, raw, unit) if set(note["message_ids"]) <= note_ids]
    prior = {e["id"]: e for e in (previous or {}).get("episodes", [])}
    removed = withdrawn_sources(paths).get(session)
    stamp = _hash(removed.stamp_payload()) if removed else "none"
    retired_ids = removed.hidden_ids(
        (row["id"], str(row.get("content") or "")) for row in raw["messages"]
    ) if removed else frozenset()
    episodes = []
    superseded = set()
    current_task = 0
    for index, (boundary, _) in enumerate(groups):
        if boundary == "goal":
            current_task = index
        if boundary == "correction":
            superseded.update(range(current_task, index))
            current_task = index
    linked = {}
    for index, (boundary, rows) in enumerate(groups):
        ids = [r["id"] for r in rows]
        key = "ep-" + _hash([source, session, ids[0]])[:24]
        for mid in ids:
            linked[mid] = None if index in superseded else key
        relevant = [n for n in notes if n["message_ids"] and set(n["message_ids"]).issubset(ids)]
        digest = _hash([VERSION, boundary, rows, relevant])
        old = prior.get(key)
        if index in superseded:
            summary = {"state": "unknown", "state_evidence": [], "items": []}
        elif (
            old
            and old.get("input_hash") == digest
            and not old.get("superseded")
            and previous.get("ledger_stamp") == stamp
            and old.get("summary_hash") == _hash(old.get("summary"))
        ):
            summary = old["summary"]
        else:
            summary = _extract(rows, relevant)
        reference = RawSessionReference(session, ids, source, None, None, None)
        episodes.append(
            {
                "id": key,
                "source": source,
                "session_id": session,
                "start": ids[0],
                "end": ids[-1],
                "message_ids": ids,
                "pointer": reference.source_ref(),
                "boundary": boundary,
                "input_hash": digest,
                "summary": summary,
                "superseded": index in superseded,
                "withdrawn": bool(
                    old
                    and old.get("withdrawn")
                    and old.get("input_hash") == digest
                    and previous.get("ledger_stamp") == stamp
                ),
            }
        )
    # Apply invalidation after cache lookup so a newly approved revision takes effect immediately.
    for e, (_, rows) in zip(episodes, groups):
        if removed:
            items = e["summary"]["items"]
            kept = [
                i
                for i in items
                if retired_ids.isdisjoint(i["message_ids"]) and not removed.blocks(i["message_ids"], i["text"])
            ]
            if len(kept) != len(items) or any(row["id"] in retired_ids for row in rows):
                e["withdrawn"] = True
                e["summary"] = {"state": "unknown", "state_evidence": [], "items": kept}
        e["summary_hash"] = _hash(e["summary"])
    # Session-wide evidence must never be attributed to just one Micro. Preserve
    # the full address list, rejecting unknown, entirely injected or retired spans.
    raw_ids = {row["id"] for row in raw["messages"]}
    decisions = [
        decision for decision in (_retained_user_decisions(groups, episodes) if superseded else [])
        if decision["text"] and retired_ids.isdisjoint(decision["message_ids"])
        and not (removed and removed.blocks(decision["message_ids"], decision["text"]))
    ]
    for note in notes:
        ids = set(note["message_ids"])
        if note["kind"] != "decision" or not ids or not ids <= raw_ids or ids & retired_ids:
            continue
        targets = {linked[mid] for mid in ids if mid in linked}
        if not targets or None in targets or (removed and removed.blocks(ids, note["text"])):
            continue
        decisions.append({"text": _clean(note["text"]), "message_ids": sorted(ids), "episodes": sorted(targets)})
    meta = unit.metadata if unit else None
    state, evidence = _session_state(groups, episodes)
    return {
        "version": VERSION,
        "model": "local-extractive",
        "prompt_version": VERSION,
        "unit_model": meta.model if meta else None,
        "unit_prompt_version": meta.prompt_version if meta else None,
        "input_hash": _hash([[e["input_hash"] for e in episodes], decisions, stamp]),
        "ledger_stamp": stamp,
        "state": state,
        "state_evidence": evidence,
        "episodes": episodes,
        "decisions": decisions,
    }


def _replaced_setting_assignments(rows, episodes):
    """Hide a superseded value in the active brief, keeping the episode evidence."""
    direct_decisions = {
        (item["message_ids"][0], item["text"])
        for episode in episodes if not episode["withdrawn"] and not episode["superseded"]
        for item in episode["summary"]["items"]
        if item["kind"] == "decision" and item["basis"] == "user" and len(item["message_ids"]) == 1
    }
    if len(direct_decisions) < 2:
        return set()
    reports = {
        (item["message_ids"][0], item["text"])
        for episode in episodes if not episode["withdrawn"] and not episode["superseded"]
        for item in episode["summary"]["items"]
        if item["kind"] == "result" and item["basis"] == "assistant" and len(item["message_ids"]) == 1
    }
    boundaries = {
        episode["start"] for episode in episodes if episode["boundary"] in {"goal", "correction", "interruption"}
    }
    previous = last_report = None
    replaced = set()
    for row in rows:
        content = str(row.get("content") or "")
        if row["id"] in boundaries:
            previous = last_report = None
        if row["role"] == "assistant":
            if (previous and (row["id"], _clean(content)) in reports
                    and confirmed_assignment(content, previous[1])):
                # A later *request* changes the goal, but only a later
                # successful application can replace the last reported value.
                if last_report and previous[1].supersedes(last_report[1]):
                    replaced.add(last_report)
                last_report = (row["id"], previous[1])
            elif previous and any(signals.SETTING_CONTEXT_CHANGE.search(clause) or signals.is_interruption(clause)
                                  for clause in _user_prose(content)):
                previous = last_report = None
            continue
        if row["role"] != "user":
            continue
        if _acknowledgment_only(list(_user_prose(content))):
            continue
        assignment = parse_setting_assignment(content)
        if assignment is None or (row["id"], _clean(content)) not in direct_decisions:
            previous = last_report = None
            continue
        if previous is not None and assignment.supersedes(previous[1]):
            replaced.add(previous)
        elif previous and assignment.identity != previous[1].identity:
            last_report = None
        previous = (row["id"], assignment)
    return replaced


def _replaced_assignment_item(item, replaced):
    if not replaced or len(item["message_ids"]) != 1:
        return False
    return (item["message_ids"][0], parse_setting_assignment(item["text"], allow_report=True)) in replaced


def project_brief(paths, artifacts, brief, unit, limit):
    raw = _raw(paths, artifacts, brief.session_id)
    previous = None
    try:
        previous = json.loads(brief.recovery_json_path.read_text(encoding="utf-8")).get("episode_recovery")
    except (OSError, ValueError, AttributeError):
        pass
    projection = build_episodes(paths, raw, unit, previous)
    current = [e for e in projection["episodes"] if not e["superseded"]]
    replaced = _replaced_setting_assignments(raw["messages"], current)

    def texts(*kinds, latest=False):
        result = []
        for e in reversed(current[-1:] if latest else current):
            for item in e["summary"]["items"]:
                if item["kind"] in kinds and item["text"] not in result:
                    if item["kind"] in {"decision", "result"} and _replaced_assignment_item(item, replaced):
                        continue
                    result.append(item["text"])
        return result[:limit]

    if not current:
        # No human-authored text. Keep this out of automatic context and changes.
        raise NoUsableMessages("no usable messages for episode recovery")
    actions = texts("next", latest=True)
    if projection["state"] == "completed":
        actions = []
    recent_task = next(
        (
            item
            for e in reversed(current)
            for item in e["summary"]["items"]
            if item["basis"] == "user"
            and item["kind"] in {"request", "decision"}
            and not signals.CONTINUATION.fullmatch(item["text"])
            and not _replaced_assignment_item(item, replaced)
        ),
        None,
    )
    if recent_task:
        projection["current_task"] = recent_task
    title = recent_task["text"] if recent_task else ""
    if not title and len(current) == 1 and not current[0]["withdrawn"]:
        title = brief.task_title
    return dict(
        episode_recovery=projection,
        summary_source="episodes",
        task_title=title,
        decisions=list(dict.fromkeys(texts("decision") + [
            d["text"] for d in projection["decisions"] if not _replaced_assignment_item(d, replaced)
        ] + texts("reason")))[
            :limit
        ],
        progress=texts("verified", "result", "failure"),
        next_actions=actions,
        open_questions=texts("question", latest=True),
        risk_notes=texts("unverified", "interruption", latest=True),
        provenance=[e["pointer"] for e in reversed(current[-limit:])],
    )
