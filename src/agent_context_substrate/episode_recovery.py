"""Local, evidence-bound recovery projections over existing raw session exports."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from .artifact_archive import archive_path_for, read_artifact_text
from .atoms import atom_content_key
from .atom_lifecycle import compute_atom_state, INACTIVE_ATOM_STATUSES, lifecycle_ledger_path, REVISABLE_ATOM_FILES
from .retrieval_atoms import load_jsonl_dicts
from .evidence import build_micro_evidence_bundle
from .llm_runtime import LLMInputSafetyOptions, sanitize_llm_text
from .long_conversation import cached_notes
from .models import RawSessionReference, UnitSummaryV2
from .paths import HarnessPaths
from .safe_paths import is_safe_project_artifact_path, safe_child_path
from .wiki_evidence import is_talk

VERSION = "episode-extract-v1"


class NoUsableMessages(ValueError):
    """A conversation contained only injected context or no recoverable text."""


SAFETY = LLMInputSafetyOptions()
CORRECTION = re.compile(r"^(?:정정|수정할게|아니[,. ]|바로잡|correction\b|actually[, ]|instead\b|i meant\b)", re.I)
SWITCH = re.compile(
    r"^(?:다른 작업|다음 작업|새로운? 주제|이제 |별개로|new (?:task|topic)|switch to|separately|moving on)", re.I
)
STOP = re.compile(r"^(?:중단해|중단$|멈춰|여기까지|보류|pause\b|stop(?!\s+hook)\b|hold off\b)", re.I)
DECISION = re.compile(r"결정|채택|선택|쓰기로|사용하기로|하기로|because\b|decided\b|we chose\b|decision\s*:", re.I)
REASON = re.compile(r"이유|때문|because\b|reason\s*:|so that\b", re.I)
REPORT = re.compile(
    r"완료했|완료됐|구현했|적용했|수정했|통과했|\b(?:done|completed|implemented|fixed|verified|finished)\b", re.I
)
UNVERIFIED = re.compile(
    r"미확인|미검증|확인하지 못|하지 않았|아직|불확실|일부만|미완료|하지 못|남아 있|"
    r"\b(?:not|never|cannot|unable|partial(?:ly)?|incomplete|unverified|pending|failed)\b|remains? to",
    re.I,
)
PROPOSAL = re.compile(
    r"제안|예정|하겠습니다|할게요|추천|\b(?:propose|suggest|recommend|plan to|will|would|could|should)\b", re.I
)
ACTION = re.compile(
    r"^(?:[-*]\s*)?(?:next(?: steps?| actions?)?|todo|후속 작업|다음 단계|남은 작업|다음 작업)\s*[:：-]\s*(.+)", re.I
)
CONFIRM = re.compile(
    r"^(?:작업 완료|완료 확인|해결됐어|해결됐습니다|확인 완료|confirmed (?:done|complete|fixed)|task complete|it works now)[.!\s]*$",
    re.I,
)
FAIL = re.compile(
    r"\b[1-9]\d*\s+(?:failed|errors?)\b|(?:exit[_ ]code|exited with code)\s*[:= ]\s*-?[1-9]\d*|traceback \(most recent|^error:|^failed\b|실패했",
    re.I,
)
PASS = re.compile(r"\b[1-9]\d*\s+passed\b|^all checks passed!?\s*$|^tests? passed[.!]?\s*$", re.I | re.M)
BLOCK = re.compile(r"중단했|진행할 수 없|\bblocked\b|cannot proceed|unable to proceed", re.I)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _clean(text):
    return " ".join(sanitize_llm_text(str(text), safety=SAFETY).split())[:320]


def _verification(row):
    if row["role"] != "tool" or row.get("tool_name") or row["content"].startswith("function_call "):
        return None
    if row.get("is_error") or FAIL.search(row["content"]):
        return "failed"
    if PASS.search(row["content"]):
        return "passed"
    return None


def segments(messages):
    """Stable left-to-right segmentation. A result stays with the turn that produced it."""
    group, boundary, size = [], "start", 0
    seen = set()
    for row in messages:
        role = row["role"]
        text = str(row.get("content") or "").strip()
        if role not in ("user", "assistant", "tool") or not text or (role != "tool" and not is_talk(role, text)):
            continue
        if row["id"] in seen:
            raise ValueError("ambiguous source message ID")
        seen.add(row["id"])
        reason = None
        if role == "user":
            if CORRECTION.search(text):
                reason = "correction"
            elif STOP.search(text):
                reason = "interruption"
            elif SWITCH.search(text):
                reason = "goal"
            elif any(_verification(m) for m in group):
                reason = "verification"
            elif any(m["role"] == "assistant" for m in group):
                reason = "turn"
        if group and (reason or (role == "user" and size + len(text) > 24000)):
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
    questions, pending = [], []
    uncertain = False
    for row in rows:
        mid, role, text = row["id"], row["role"], row["content"].strip()
        if role == "user":
            if STOP.search(text):
                state, proof = "blocked", [mid]
                add("interruption", text, [mid], "user")
            elif CONFIRM.fullmatch(text):
                state, proof = "completed", [mid]
                pending.clear()
                questions.clear()
                add("result", text, [mid], "user")
            else:
                state, proof = "active", [mid]
                add("decision" if CORRECTION.search(text) or DECISION.search(text) else "request", text, [mid], "user")
                if text.endswith(("?", "？")):
                    questions.append((text, mid))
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
                state, proof = "active", [mid]
        else:
            if row.get("phase") == "commentary":
                continue
            if not PROPOSAL.search(text[:140]) and not UNVERIFIED.search(text[:140]) and not text.endswith("?"):
                questions.clear()
            for line in text.splitlines():
                line = line.strip().strip("*").strip()
                if not line:
                    continue
                if action := ACTION.match(line):
                    pending.append((action[1], mid))
                elif UNVERIFIED.search(line) or BLOCK.search(line):
                    add("unverified", line, [mid], "assistant")
                    uncertain = True
                    if BLOCK.search(line):
                        state, proof = "blocked", [mid]
                elif PROPOSAL.search(line):
                    add("proposal", line, [mid], "assistant")
                elif REPORT.search(line):
                    report_id = mid
                    add("result", line, [mid], "assistant")
                elif DECISION.search(line):
                    add("decision", line, [mid], "assistant")
                if REASON.search(line):
                    add("reason", line, [mid], "assistant")
        if role == "user" and (action := ACTION.match(text)):
            pending.append((action[1], mid))
    pending = [
        (text, mid)
        for text, mid in pending
        if text.strip().lower().rstrip(".") not in {"none", "nothing", "없음", "없습니다"}
    ]
    if (
        pass_id is not None
        and report_id is not None
        and not uncertain
        and not pending
        and not questions
        and state != "blocked"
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
    return {
        "state": state,
        "state_evidence": proof,
        "items": [item for values in by_kind.values() for item in values[-6:]],
    }


def _withdrawals(paths, session_id):
    """Only effective, approved changes to this session invalidate its projection."""
    if not lifecycle_ledger_path(paths).is_file():
        return []
    state = compute_atom_state(paths)
    removed = []
    for kind, filename in REVISABLE_ATOM_FILES.items():
        path = paths.data_dir / "atoms" / filename
        if not path.is_file():
            continue
        for atom in load_jsonl_dicts(path):
            if atom.get("session_id") != session_id and not any(
                ref.partition(":")[2].partition("#")[0] == session_id for ref in atom.get("source_refs", [])
            ):
                continue
            key = atom.get("content_key") or atom_content_key(kind, atom.get("text", ""))
            entry = state.atoms.get(key)
            if entry and entry.status in INACTIVE_ATOM_STATUSES:
                removed.append((entry.text.casefold(), sorted(atom.get("evidence_message_ids") or [])))
    # The original extraction can have been replaced since review.
    for event_id, event in state.events.items():
        if state.event_status[event_id] != "approved" or not event.target_text:
            continue
        if any(ref.partition(":")[2].partition("#")[0] == session_id for ref in event.evidence_refs) or any(
            key.startswith(session_id + "-") for key in event.target_atom_ids
        ):
            if state.status_of(event.target_key) in INACTIVE_ATOM_STATUSES:
                removed.append((event.target_text.casefold(), []))
    return sorted(removed)


def ledger_stamp(paths, session_id):
    removed = _withdrawals(paths, session_id)
    return _hash(removed) if removed else "none"


def outdated(root, brief):
    stamp = (brief.get("episode_recovery") or {}).get("ledger_stamp")
    return bool(stamp and stamp != ledger_stamp(HarnessPaths(project_root=root), brief["session_id"]))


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
    notes = _notes(paths, raw, unit)
    prior = {e["id"]: e for e in (previous or {}).get("episodes", [])}
    removed = _withdrawals(paths, session)
    stamp = _hash(removed) if removed else "none"
    retired_ids = {mid for _, ids in removed for mid in ids}
    inactive = [text for text, _ in removed if text]
    episodes = []
    groups = list(segments(raw["messages"]))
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
        if inactive:
            items = e["summary"]["items"]
            kept = [
                i
                for i in items
                if not retired_ids.intersection(i["message_ids"])
                and not any(text in i["text"].casefold() for text in inactive)
            ]
            if len(kept) != len(items) or any(row["id"] in retired_ids for row in rows):
                e["withdrawn"] = True
                e["summary"] = {"state": "unknown", "state_evidence": [], "items": kept}
        e["summary_hash"] = _hash(e["summary"])
    # Session-wide evidence must never be attributed to just one Micro. Preserve
    # the full address list, rejecting unknown, entirely injected or retired spans.
    raw_ids = {row["id"] for row in raw["messages"]}
    decisions = []
    for note in notes:
        ids = set(note["message_ids"])
        if note["kind"] != "decision" or not ids or not ids <= raw_ids or ids & retired_ids:
            continue
        targets = {linked[mid] for mid in ids if mid in linked}
        if not targets or None in targets or any(t in note["text"].casefold() for t in inactive):
            continue
        decisions.append({"text": _clean(note["text"]), "message_ids": sorted(ids), "episodes": sorted(targets)})
    meta = unit.metadata if unit else None
    last = episodes[-1]["summary"] if episodes else {"state": "unknown", "state_evidence": []}
    return {
        "version": VERSION,
        "model": "local-extractive",
        "prompt_version": VERSION,
        "unit_model": meta.model if meta else None,
        "unit_prompt_version": meta.prompt_version if meta else None,
        "input_hash": _hash([[e["input_hash"] for e in episodes], decisions, stamp]),
        "ledger_stamp": stamp,
        "state": last["state"],
        "state_evidence": last["state_evidence"],
        "episodes": episodes,
        "decisions": decisions,
    }


def project_brief(paths, artifacts, brief, unit, limit):
    raw = _raw(paths, artifacts, brief.session_id)
    previous = None
    try:
        previous = json.loads(brief.recovery_json_path.read_text(encoding="utf-8")).get("episode_recovery")
    except (OSError, ValueError, AttributeError):
        pass
    projection = build_episodes(paths, raw, unit, previous)
    current = [e for e in projection["episodes"] if not e["superseded"]]

    def texts(*kinds, latest=False):
        result = []
        for e in reversed(current[-1:] if latest else current):
            for item in reversed(e["summary"]["items"]):
                if item["kind"] in kinds and item["text"] not in result:
                    result.append(item["text"])
        return result[:limit]

    if not current:
        # No human-authored text. Keep this out of automatic context and changes.
        raise NoUsableMessages("no usable messages for episode recovery")
    actions = texts("next", latest=True)
    if projection["state"] == "completed":
        actions = []
    elif (
        unit
        and unit.session_id == brief.session_id
        and not actions
        and not any(e["superseded"] for e in projection["episodes"])
        and projection["ledger_stamp"] == "none"
    ):
        # Preserve the V2 action list as suggestions only. Do not turn old questions into actions.
        actions = ["[Unit V2 · unverified] " + _clean(item) for item in unit.next_actions[:limit] if item.strip()]
    return dict(
        episode_recovery=projection,
        summary_source="episodes",
        decisions=list(dict.fromkeys([d["text"] for d in projection["decisions"]] + texts("decision", "reason")))[
            :limit
        ],
        progress=texts("verified", "result", "failure"),
        next_actions=actions,
        open_questions=texts("question", latest=True),
        risk_notes=texts("unverified", "interruption", latest=True),
        provenance=[e["pointer"] for e in reversed(current[-limit:])],
    )
