"""Measure episode-backed SessionStart recovery on fictional, pre-labeled Codex sessions."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from typing import Any
import unicodedata


FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/episode_quality/development.json"
STATES = {"active", "blocked", "completed", "unknown"}
START = datetime.now(timezone.utc) - timedelta(minutes=1)
STATE_HEADING = re.compile(r"^Work state: ([a-z]+) \(evidence IDs: (.*?)\)$", re.MULTILINE)


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def valid_evidence_ids(ids: object, message_count: int, *, allow_empty: bool = False) -> bool:
    return (
        isinstance(ids, list)
        and (allow_empty or bool(ids))
        and all(type(mid) is int and 1 <= mid <= message_count for mid in ids)
        and len(set(ids)) == len(ids)
    )


def validate_fixture(data: dict[str, Any]) -> None:
    if data["split"] not in {"development", "admission", "validation"} or not data["cases"]:
        raise ValueError("Expected a labeled development, admission, or validation split")
    seen = set()
    for case in data["cases"]:
        case_id = case["id"]
        if not re.fullmatch(r"[a-z0-9-]+", case_id) or case_id in seen:
            raise ValueError(f"Invalid or duplicate case ID: {case_id}")
        seen.add(case_id)
        messages = case["messages"]
        if len(messages) < 2 or case["language"] not in {"ko", "en"} or case["state"] not in STATES:
            raise ValueError(f"Invalid case metadata: {case_id}")
        for message in messages:
            role, text, *metadata = message
            if role not in {"user", "assistant", "tool"} or not text.strip():
                raise ValueError(f"Invalid message: {case_id}")
            if metadata and (
                len(metadata) != 1 or (role, metadata[0]) not in {("assistant", "commentary"), ("tool", 0), ("tool", 1)}
            ):
                raise ValueError(f"Invalid message metadata: {case_id}")
        state_ids = case["state_ids"]
        if not isinstance(state_ids, list) or not state_ids or any(
            not valid_evidence_ids(ids, len(messages), allow_empty=case["state"] == "unknown") for ids in state_ids
        ):
            raise ValueError(f"Invalid state evidence: {case_id}")
        for field in ("decisions", "actions"):
            anchors = set()
            for anchor, ids in case.get(field, []):
                normalized = normalize(anchor)
                if not normalized or normalized in anchors or not valid_evidence_ids(ids, len(messages)):
                    raise ValueError(f"Invalid {field} label: {case_id}")
                if not any(normalized in normalize(messages[mid - 1][1]) for mid in ids):
                    raise ValueError(f"Label absent from its declared sources: {case_id} {field} {ids}")
                anchors.add(normalized)
        if case["state"] in {"completed", "unknown"} and case.get("actions"):
            raise ValueError(f"Unexpected action label: {case_id}")


def event(message: list, number: int) -> dict:
    role, text, *metadata = message
    if role == "tool":
        payload = {
            "type": "custom_tool_call_output",
            "call_id": f"call-{number}",
            "output": json.dumps({"exit_code": metadata[0] if metadata else 0, "output": text}),
        }
    else:
        payload = {"type": {"user": "user_message", "assistant": "agent_message"}[role], "message": text}
        if metadata:
            payload["phase"] = metadata[0]
    return {"timestamp": (START + timedelta(seconds=number)).isoformat(), "payload": payload}


def finalize_case(case: dict, root: Path) -> tuple[dict, str]:
    from agent_context_substrate.codex_integration import run_codex_thread_finalize_pipeline
    from agent_context_substrate.session_start import find_recent_recovery_brief, render_session_start_context

    thread = case["id"]
    home, workspace, project, wiki = (root / name for name in ("codex", "workspace", "project", "wiki"))
    home.mkdir(parents=True)
    workspace.mkdir()
    wiki.mkdir()
    events = [event(message, number) for number, message in enumerate(case["messages"], 1)]
    rollout = home / f"{thread}.jsonl"
    rollout.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in events), encoding="utf-8")
    started, ended = events[0]["timestamp"], events[-1]["timestamp"]
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
        db.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at TEXT, updated_at TEXT, "
            "cwd TEXT, title TEXT, archived INTEGER)"
        )
        db.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, 0)",
            (thread, str(rollout), started, ended, str(workspace), thread),
        )
        db.commit()
    result = run_codex_thread_finalize_pipeline(
        thread_id=thread,
        codex_home=home,
        project_root=project,
        wiki_root=wiki,
        summary_mode="heuristic",
        wiki_auto_mode="off",
    )
    bundle = json.loads(result.raw_export_path.read_text(encoding="utf-8"))
    actual = [(row["id"], row["role"], normalize(row["content"])) for row in bundle["messages"]]
    expected = [(i, message[0], normalize(message[1])) for i, message in enumerate(case["messages"], 1)]
    if actual != expected:
        raise RuntimeError(f"Finalized raw messages differ from fictional transcript: {thread}")
    brief = json.loads(result.recovery_json_path.read_text(encoding="utf-8"))
    found = find_recent_recovery_brief(project_root=project, cwd=str(workspace))
    return brief, render_session_start_context(found) if found else ""


def section(context: str, heading: str) -> list[str]:
    marker = f"\n{heading}:\n"
    tail = context.partition(marker)[2]
    values = []
    for line in tail.splitlines():
        if not line.startswith("- "):
            break
        values.append(line[2:])
    return values


def recovery_items(brief: dict, kind: str) -> list[dict]:
    projection = brief.get("episode_recovery") or {}
    episodes = [episode for episode in projection.get("episodes", []) if not episode["superseded"]]
    if kind == "next":
        episodes = episodes[-1:]
    items = [item for episode in episodes for item in episode["summary"]["items"] if item["kind"] == kind]
    if kind == "decision":
        items.extend(projection.get("decisions", []))
    return items


def displays_item(value: str, text: str) -> bool:
    displayed, source = normalize(value), normalize(text)
    return displayed == source or (displayed.endswith("…") and source.startswith(displayed[:-1]))


def score_labels(labels: list, visible: list[str], items: list[dict], message_count: int) -> list[dict]:
    findings = []
    for anchor, ids in labels:
        normalized = normalize(anchor)
        displayed = [value for value in visible if normalized in normalize(value)]
        sources = [
            {index for index, item in enumerate(items) if displays_item(value, item["text"])} for value in displayed
        ]
        cited = {index: items[index].get("message_ids") for index in sorted(set().union(*sources))}
        evidence_ids = list(cited.values())
        expected = sorted(ids)
        supported = {
            index for index, observed in cited.items()
            if valid_evidence_ids(observed, message_count) and sorted(observed) == expected
        }
        recovered = any(row and row <= supported for row in sources)
        findings.append(
            {
                "required_anchor": anchor,
                "expected_evidence_ids": ids,
                "observed_evidence_ids": evidence_ids,
                "result": "recovered" if recovered else "wrong_or_missing_evidence" if displayed else "not_displayed",
            }
        )
    return findings


def score(case: dict, brief: dict, context: str) -> dict:
    projection = brief.get("episode_recovery") or {}
    headings = list(STATE_HEADING.finditer(context))
    match = headings[0] if len(headings) == 1 else None
    state = match[1] if match else "unavailable"
    displayed_completion = any(heading[1] == "completed" for heading in headings)
    try:
        evidence = json.loads(match[2]) if match else None
    except ValueError:
        evidence = None
    message_count = len(case["messages"])
    valid_state_evidence = valid_evidence_ids(evidence, message_count, allow_empty=state == "unknown")
    state_ids_supported = valid_state_evidence and any(
        sorted(evidence) == sorted(ids) for ids in case["state_ids"]
    )
    projection_evidence = projection.get("state_evidence")
    recovery_output_valid = (
        state in STATES
        and valid_state_evidence
        and projection.get("state") == state
        and valid_evidence_ids(projection_evidence, message_count, allow_empty=state == "unknown")
        and projection_evidence == evidence
        and any(not episode["superseded"] for episode in projection.get("episodes", []))
    )
    decisions = section(context, "Decisions")
    actions = section(context, "Next actions")
    decision_findings = score_labels(
        case.get("decisions", []), decisions, recovery_items(brief, "decision"), message_count
    )
    action_findings = score_labels(case.get("actions", []), actions, recovery_items(brief, "next"), message_count)
    brief_actions = brief.get("next_actions", [])
    return {
        "id": case["id"],
        "language": case["language"],
        "features": case["features"],
        "expected_state": case["state"],
        "state": state,
        "state_evidence_ids": evidence if isinstance(evidence, list) else [],
        "projection_state": projection.get("state"),
        "recovery_output_valid": recovery_output_valid,
        "state_recovered_with_evidence": state == case["state"] and state_ids_supported,
        "false_completion": case["state"] != "completed" and (displayed_completion or projection.get("state") == "completed"),
        "unsupported_completion_evidence": case["state"] == "completed" and displayed_completion and not state_ids_supported,
        "completed_with_actions": case["state"] == "completed" and bool(actions or brief_actions),
        "decision_findings": decision_findings,
        "action_findings": action_findings,
        "missed_next": bool(action_findings) and any(row["result"] != "recovered" for row in action_findings),
        "stale_decisions": [
            anchor
            for anchor in case.get("stale_decisions", [])
            if any(normalize(anchor) in normalize(value) for value in decisions)
        ],
        "stale_actions": [
            anchor
            for anchor in case.get("stale_actions", [])
            if any(normalize(anchor) in normalize(value) for value in actions)
        ],
        "unlabeled_actions": [
            value
            for value in actions
            if not any(normalize(anchor) in normalize(value) for anchor, _ in case.get("actions", []))
        ],
        "task_recovered": (
            normalize(case["task"]) in normalize(brief.get("task_title", "") or "") if "task" in case else None
        ),
        "displayed_decisions": decisions,
        "displayed_actions": actions,
        "brief_actions": brief_actions,
        "context_characters": len(context),
    }


def fraction(number: int, total: int) -> dict:
    return {"count": number, "total": total, "rate": round(number / total, 4) if total else None}


def aggregate(rows: list[dict], *, expected_case_ids: set[str]) -> dict:
    case_results_complete = len(rows) == len(expected_case_ids) and {row["id"] for row in rows} == expected_case_ids
    decisions = [finding for row in rows for finding in row["decision_findings"]]
    eligible_next = [row for row in rows if row["action_findings"]]
    complete = sum(row["expected_state"] == "completed" for row in rows)
    recovered_decisions = sum(row["result"] == "recovered" for row in decisions)
    missed_next = sum(row["missed_next"] for row in eligible_next)
    false_complete = sum(row["false_completion"] for row in rows)
    completed_actions = sum(row["completed_with_actions"] for row in rows)
    unsupported_complete = sum(row["unsupported_completion_evidence"] for row in rows)
    invalid_outputs = sum(not row["recovery_output_valid"] for row in rows)
    stale_decisions = sum(bool(row["stale_decisions"]) for row in rows)
    stale_actions = sum(bool(row["stale_actions"]) for row in rows)
    return {
        "cases": len(rows),
        "expected_cases": len(expected_case_ids),
        "case_results_complete": case_results_complete,
        "languages": dict(Counter(row["language"] for row in rows)),
        "actual_states": dict(Counter(row["expected_state"] for row in rows)),
        "observed_states": dict(Counter(row["state"] for row in rows)),
        "decision_recovery": fraction(recovered_decisions, len(decisions)),
        "incomplete_session_next_miss": fraction(missed_next, len(eligible_next)),
        "false_completion": fraction(false_complete, len(rows) - complete),
        "unsupported_completion_evidence": fraction(unsupported_complete, complete),
        "completed_with_actions": fraction(completed_actions, complete),
        "correct_state_with_evidence": fraction(sum(row["state_recovered_with_evidence"] for row in rows), len(rows)),
        "invalid_recovery_outputs": invalid_outputs,
        "sessions_with_stale_decisions": stale_decisions,
        "sessions_with_stale_actions": stale_actions,
        "sessions_with_unlabeled_actions": sum(bool(row["unlabeled_actions"]) for row in rows),
        "synthetic_thresholds_met": bool(
            case_results_complete
            and decisions
            and eligible_next
            and 0 < complete < len(rows)
            and recovered_decisions * 10 >= len(decisions) * 9
            and missed_next * 5 <= len(eligible_next)
            and false_complete == unsupported_complete == completed_actions == 0
            and invalid_outputs == stale_decisions == stale_actions == 0
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--expect-sha256", required=True, help="Expected hash of the frozen fixture")
    parser.add_argument("--wheel", type=Path, help="Evaluate an existing wheel instead of the current installation")
    parser.add_argument("--output", type=Path, help="Write the per-case recovery measurements here")
    parser.add_argument("--require-thresholds", action="store_true", help="Exit 1 when the synthetic thresholds fail")
    parser.add_argument("--expect-wheel-sha256", help="Check the wheel before importing it")
    args = parser.parse_args()
    fixture_bytes = args.fixture.read_bytes()
    digest = sha256(fixture_bytes).hexdigest()
    if digest != args.expect_sha256.casefold():
        parser.error(f"fixture SHA-256 is {digest}, expected {args.expect_sha256}")
    fixture = json.loads(fixture_bytes)
    validate_fixture(fixture)
    wheel_hash = None
    if args.expect_wheel_sha256 and not args.wheel:
        parser.error("--expect-wheel-sha256 requires --wheel")
    if args.wheel:
        wheel = args.wheel.resolve(strict=True)
        if wheel.suffix != ".whl" or "agent_context_substrate" in sys.modules:
            parser.error("Specify a .whl in a clean interpreter")
        wheel_hash = sha256(wheel.read_bytes()).hexdigest()
        if args.expect_wheel_sha256 and wheel_hash != args.expect_wheel_sha256.casefold():
            parser.error("Wheel SHA-256 mismatch")
        sys.path.insert(0, str(wheel))
    import agent_context_substrate

    if args.wheel and not Path(agent_context_substrate.__file__).is_relative_to(wheel):
        parser.error("Package was not loaded from the specified wheel")
    # Explicitly opt into the episode path; finalization otherwise uses the default legacy projection.
    original = os.environ.get("ACS_EPISODE_RECOVERY")
    os.environ["ACS_EPISODE_RECOVERY"] = "1"
    try:
        with TemporaryDirectory(prefix="acs-episode-quality-") as scratch:
            rows = [score(case, *finalize_case(case, Path(scratch) / case["id"])) for case in fixture["cases"]]
    finally:
        if original is None:
            os.environ.pop("ACS_EPISODE_RECOVERY", None)
        else:
            os.environ["ACS_EPISODE_RECOVERY"] = original
    metrics = aggregate(rows, expected_case_ids={case["id"] for case in fixture["cases"]})
    report = {
        "scope": "fictional synthetic engineering evaluation",
        "split": fixture["split"],
        "fixture_sha256": digest,
        "wheel_sha256": wheel_hash,
        "implementation": str(agent_context_substrate.__file__),
        "summary_mode": "heuristic",
        "metrics": metrics,
        "cases": rows,
    }
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            report if args.output is None else {key: value for key, value in report.items() if key != "cases"},
            ensure_ascii=False,
            indent=2,
        )
    )
    return int(args.require_thresholds and not metrics["synthetic_thresholds_met"])


if __name__ == "__main__":
    raise SystemExit(main())
