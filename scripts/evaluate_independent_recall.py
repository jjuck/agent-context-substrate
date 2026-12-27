"""Evaluate evidence retrieval on isolated, fictional Codex sessions."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import re
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import TYPE_CHECKING
import unicodedata
from uuid import NAMESPACE_URL, uuid5

if TYPE_CHECKING:
    from agent_context_substrate.retrieval_types import RetrievalHit, RetrievalHitDetail


FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/independent_recall/corpus.json"
LIMIT = 5
ROUTES = {
    "knowledge-lexical": {"backend": "lexical"},
    "knowledge-hybrid": {"backend": "hybrid"},
    "conversation": {"mode": "conversation"},
}
LABELS = ("requires", "acknowledges", "conflicts")
CODEX_REF = re.compile(r"codex-thread:([a-z0-9-]+)#messages=([1-9][0-9]*(?:,[1-9][0-9]*)*)")
PASSAGE_REF = re.compile(r"([a-z0-9-]+)#([0-9]+)")
TURN_LINE = re.compile(r"^\[([1-9][0-9]*)\]\s+(.+)$")
MATCH_BLOCK = re.compile(
    r"^\[[^\n]* assistant <- match\]\n(.*?)"
    r"(?=^\[[^\n]* (?:user|assistant|commentary|tool|system)(?: <- match| \(other request\))?\]\n|\Z)",
    re.MULTILINE | re.DOTALL,
)


@dataclass(frozen=True)
class TextEvidence:
    source_refs: frozenset[tuple[str, int]]
    text: str
    source_texts: tuple[tuple[tuple[str, int], str], ...] = ()


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _require_identifier(value: str) -> None:
    if not re.fullmatch(r"[a-z0-9-]+", value):
        raise ValueError(f"Invalid fixture identifier: {value!r}")


def load_fixture(path: Path) -> tuple[dict, str]:
    raw = path.read_bytes()
    data = json.loads(raw)
    sessions = {}
    for session in data["sessions"]:
        key = session["id"]
        _require_identifier(key)
        _require_identifier(session["workspace"])
        if key in sessions or not session["turns"]:
            raise ValueError(f"Duplicate or empty session: {key}")
        if not isinstance(session.get("title", ""), str):
            raise ValueError(f"Invalid session title: {key}")
        if datetime.fromisoformat(session["at"]).utcoffset() is None:
            raise ValueError(f"Missing timestamp offset: {key}")
        for request, answer in session["turns"]:
            if not request.strip() or not answer.strip():
                raise ValueError(f"Empty turn in {key}")
        sessions[key] = session
    query_ids = set()
    for query in data["questions"]:
        key = query["id"]
        if key in query_ids or not query["text"].strip():
            raise ValueError(f"Duplicate or empty query: {key}")
        query_ids.add(key)
        if bool(query.get("requires")) == bool(query.get("unavailable")):
            raise ValueError(f"Expected required evidence or an unavailable reason: {key}")
        if query.get("acknowledges") and not query.get("unavailable"):
            raise ValueError(f"Unexpected unavailable-data acknowledgement: {key}")
        for label in LABELS:
            for evidence in query.get(label, []):
                session = sessions[evidence["session"]]
                turn = evidence["turn"]
                if type(turn) is not int or not 1 <= turn <= len(session["turns"]):
                    raise ValueError(f"Unknown evidence turn for {key}")
                answer = normalize(session["turns"][turn - 1][1])
                phrases = evidence["anchors"]
                if not isinstance(phrases, list) or any(not isinstance(phrase, str) for phrase in phrases):
                    raise ValueError(f"Invalid evidence anchors: {key}")
                anchors = [normalize(phrase) for phrase in phrases]
                if not anchors or any(not phrase or phrase not in answer for phrase in anchors):
                    raise ValueError(f"Evidence anchor missing from the annotated answer: {key}")
    if not data["questions"]:
        raise ValueError("Expected a nonempty question set")
    return data, sha256(raw).hexdigest()


def with_opaque_session_ids(data: dict) -> dict:
    """Replace session identifiers with stable UUIDs derived only from their order."""
    session_ids = {
        session["id"]: str(uuid5(NAMESPACE_URL, f"acs-independent-recall/session/v1/{position}"))
        for position, session in enumerate(data["sessions"], 1)
    }
    return {
        **data,
        "sessions": [row | {"id": session_ids[row["id"]]} for row in data["sessions"]],
        "questions": [
            row | {
                label: [evidence | {"session": session_ids[evidence["session"]]} for evidence in row[label]]
                for label in LABELS if label in row
            }
            for row in data["questions"]
        ],
    }


def finalize_sessions(sessions: list[dict], work: Path) -> tuple[dict, dict[tuple[str, int], int]]:
    from agent_context_substrate.codex_integration import run_codex_thread_finalize_pipeline

    codex_home = work / "codex"
    rollouts = codex_home / "sessions"
    rollouts.mkdir(parents=True)
    roots = {"project_root": work / "project", "wiki_root": work / "wiki"}
    roots["wiki_root"].mkdir()
    with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as db:
        db.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at TEXT, updated_at TEXT, "
            "cwd TEXT, title TEXT, archived INTEGER)"
        )
        # Import newest first to distinguish session time from processing order.
        order = sorted(sessions, key=lambda row: datetime.fromisoformat(row["at"]), reverse=True)
        for session in order:
            rollout = rollouts / f"{session['id']}.jsonl"
            started = datetime.fromisoformat(session["at"])
            workspace = work / "workspaces" / session["workspace"]
            workspace.mkdir(parents=True, exist_ok=True)
            events = []
            for number, (request, answer) in enumerate(session["turns"]):
                for second, (kind, message) in enumerate((("user_message", request), ("agent_message", answer))):
                    timestamp = started + timedelta(minutes=number, seconds=second)
                    events.append({"timestamp": timestamp.isoformat(), "payload": {"type": kind, "message": message}})
            rollout.write_text(
                "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n", encoding="utf-8"
            )
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, 0)",
                (
                    session["id"], str(rollout), started.isoformat(), events[-1]["timestamp"],
                    # No task label, query ID or answer tokens in a missing title.
                    str(workspace), session.get("title", "").strip() or "(untitled)",
                ),
            )
        db.commit()
    message_ids = {}
    for session in order:
        thread = session["id"]
        result = run_codex_thread_finalize_pipeline(
            thread_id=thread, codex_home=codex_home, summary_mode="heuristic", **roots
        )
        messages = json.loads(result.raw_export_path.read_text(encoding="utf-8"))["messages"]
        if len(messages) != len(session["turns"]) * 2:
            raise RuntimeError(f"Unexpected number of finalized messages for {thread}")
        for number, (request, answer) in enumerate(session["turns"], 1):
            user, assistant = messages[(number - 1) * 2 : number * 2]
            if (
                user["role"] != "user" or assistant["role"] != "assistant"
                or normalize(user["content"]) != normalize(request)
                or normalize(assistant["content"]) != normalize(answer)
            ):
                raise RuntimeError(f"Finalized messages differ from the fixture at {thread}, turn {number}")
            message_ids[(thread, number)] = int(assistant["id"])
    return roots, message_ids


def codex_refs(provenance: list[str]) -> frozenset[tuple[str, int]]:
    return frozenset(
        (match[1], int(number))
        for ref in provenance
        if (match := CODEX_REF.fullmatch(ref))
        for number in match[2].split(",")
    )


def conversation_passage_ids(index: Path) -> dict[tuple[str, int], int] | None:
    with closing(sqlite3.connect(f"{index.resolve().as_uri()}?mode=ro", uri=True)) as db:
        columns = {column[1] for column in db.execute("PRAGMA table_info(passages)")}
        if "message_id" not in columns:
            return None  # Older wheels cannot identify a raw message from its passage position.
        return {
            (thread, position): message_id
            for thread, position, message_id in db.execute(
                "SELECT session, position, message_id FROM passages WHERE role='assistant' AND message_id IS NOT NULL"
            )
        }


def conversation_evidence(
    detail: RetrievalHitDetail, sessions: dict[str, dict], message_ids: dict[tuple[str, int], int],
    passage_ids: dict[tuple[str, int], int] | None = None,
) -> TextEvidence:
    reference = PASSAGE_REF.fullmatch(str(detail.metadata.get("reference", "")))
    matches = MATCH_BLOCK.findall(detail.content)
    if reference is None or reference[1] not in sessions or len(matches) != 1:
        return TextEvidence(frozenset(), "")
    thread, position = reference[1], int(reference[2])
    header = detail.content.split("\n[", 1)[0]
    request = next(
        (line.removeprefix("Request: ") for line in header.splitlines() if line.startswith("Request: ")), ""
    )
    body = normalize(matches[0])
    request = normalize(request)
    refs = {
        (thread, message_ids[thread, number])
        for number, (expected_request, answer) in enumerate(sessions[thread]["turns"], 1)
        if request == normalize(expected_request) and body and body in normalize(answer)
    }
    if passage_ids is not None:
        refs = {ref for ref in refs if passage_ids.get((thread, position)) == ref[1]}
    return TextEvidence(frozenset(refs) if len(refs) == 1 else frozenset(), body)


def knowledge_evidence(
    hit: RetrievalHit, detail: RetrievalHitDetail, assistant_refs: frozenset[tuple[str, int]],
) -> TextEvidence:
    empty = TextEvidence(frozenset(), "")
    if hit.source_type not in ("micro_summary", "unit_summary"):
        # Aggregate hits do not select the item that supports a given turn.
        return empty
    refs = codex_refs(hit.provenance) & assistant_refs
    if "source_ref" in detail.metadata:
        # Each extracted line carries its own message ID. A user request or
        # another assistant reply in the same extract cannot lend its text.
        ids = {mid for mid in detail.metadata.get("evidence_message_ids", []) if type(mid) is int}
        refs &= codex_refs([detail.metadata["source_ref"]])
        texts = {}
        for line in detail.content.splitlines():
            if match := TURN_LINE.fullmatch(line):
                texts.setdefault(int(match[1]), []).append(match[2])
        bound = tuple(
            (ref, normalize(" ".join(texts[ref[1]]))) for ref in sorted(refs) if ref[1] in ids and ref[1] in texts
        )
        return TextEvidence(frozenset(ref for ref, _ in bound), "", bound)

    # Legacy summary hits open the containing packet. Select the item, and
    # accept its unsegmented evidence text only for a single assistant turn.
    key = "micro" if hit.source_type == "micro_summary" else "unit"
    item_id = detail.metadata["item_id"]
    rows = json.loads(detail.content)[f"{key}_summaries"]
    chosen = [row for row in rows if row.get(f"{key}_id") == item_id]
    if len(chosen) != 1:
        return empty
    item = chosen[0]
    pointer = item.get("provenance") or {}
    if pointer.get("source") != "codex":
        return empty
    refs &= frozenset((pointer.get("session_id"), mid) for mid in pointer.get("message_ids", []) if type(mid) is int)
    if len(refs) != 1:
        return empty
    fields = ("summary", "outcome", "key_points") if key == "micro" else ("decisions", "progress")
    evidence = []
    for field in fields:
        value = item.get(field)
        if isinstance(value, str):
            evidence.append(value)
        elif isinstance(value, list):
            evidence.extend(text for text in value if isinstance(text, str))
    return TextEvidence(refs, normalize(" ".join(evidence)))


def matching_labels(
    query: dict, evidence: TextEvidence, message_ids: dict[tuple[str, int], int], label: str
) -> set[int]:
    matches = set()
    bound = dict(evidence.source_texts)
    for number, row in enumerate(query.get(label, []), 1):
        thread = row["session"]
        ref = thread, message_ids[thread, row["turn"]]
        text = bound.get(ref, "")
        if not bound and evidence.source_refs == {ref}:
            text = evidence.text
        if text and all(normalize(anchor) in text for anchor in row["anchors"]):
            matches.add(number)
    return matches


def score_question(
    query: dict,
    hits: list[RetrievalHit],
    opened: list[TextEvidence],
    message_ids: dict[tuple[str, int], int],
) -> dict:
    hits = hits[:LIMIT]
    opened = opened[:LIMIT]
    if len(opened) != len(hits):
        raise ValueError("Each scored hit must have exactly one opened evidence record")
    selected = {
        label: [matching_labels(query, evidence, message_ids, label) for evidence in opened]
        for label in LABELS
    }
    previews = [normalize(hit.snippet) for hit in hits]
    visible = {
        label: [
            {n for n in matched if all(normalize(anchor) in preview for anchor in query[label][n - 1]["anchors"])}
            for matched, preview in zip(selected[label], previews)
        ]
        for label in LABELS
    }
    surfaces = {}
    for surface, matches in (("preview", visible), ("selected", selected)):
        surfaces[surface] = {
            "first_rank": next((rank for rank, refs in enumerate(matches["requires"], 1) if refs), None),
            "required_at_1": len(matches["requires"][0]) if hits else 0,
            "required_at_5": len(set().union(*matches["requires"])),
            "acknowledgement_rank": next(
                (rank for rank, refs in enumerate(matches["acknowledges"], 1) if refs), None
            ),
            "conflict_rank": next((rank for rank, refs in enumerate(matches["conflicts"], 1) if refs), None),
        }
    return {
        "id": query["id"], "category": query["category"], "hit_count": len(hits),
        "required_count": len(query.get("requires", [])), "has_conflict_label": bool(query.get("conflicts")),
        "has_acknowledgement": bool(query.get("acknowledges")),
        "hits_without_turn_attribution": sum(not evidence.source_refs for evidence in opened),
        **surfaces,
    }


def ratio(numerator: float | int, denominator: int) -> dict:
    return {
        "numerator": numerator, "denominator": denominator,
        "value": round(numerator / denominator, 4) if denominator else None,
    }


def summarize(rows: list[dict], surface: str) -> dict:
    answerable = [row for row in rows if row["required_count"]]
    unavailable = [row for row in rows if not row["required_count"]]
    labelled_conflicts = [row for row in rows if row["has_conflict_label"]]
    acknowledgements = [row for row in unavailable if row["has_acknowledgement"]]
    rank = [row[surface]["first_rank"] for row in answerable]
    return {
        "hit_at_1": ratio(sum(r == 1 for r in rank), len(answerable)),
        "recall_at_5": ratio(sum(r is not None for r in rank), len(answerable)),
        "all_evidence_at_1": ratio(
            sum(row[surface]["required_at_1"] == row["required_count"] for row in answerable), len(answerable)
        ),
        "all_evidence_at_5": ratio(
            sum(row[surface]["required_at_5"] == row["required_count"] for row in answerable), len(answerable)
        ),
        "mrr_at_5": ratio(sum(1 / r for r in rank if r is not None), len(answerable)),
        "labelled_conflict_at_1": ratio(
            sum(row[surface]["conflict_rank"] == 1 for row in labelled_conflicts), len(labelled_conflicts)
        ),
        "labelled_conflict_at_5": ratio(
            sum(row[surface]["conflict_rank"] is not None for row in labelled_conflicts), len(labelled_conflicts)
        ),
        "empty_when_unavailable": ratio(sum(row["hit_count"] == 0 for row in unavailable), len(unavailable)),
        "acknowledgement_at_5": ratio(
            sum(row[surface]["acknowledgement_rank"] is not None for row in acknowledgements), len(acknowledgements)
        ),
        "unavailable_nonempty_without_acknowledgement": ratio(
            sum(row["hit_count"] > 0 and row[surface]["acknowledgement_rank"] is None for row in unavailable),
            len(unavailable),
        ),
        "hits_without_turn_attribution": ratio(
            sum(row["hits_without_turn_attribution"] for row in rows), sum(row["hit_count"] for row in rows),
        ),
    }


def evaluate(data: dict, work: Path, routes: list[str], repeats: int, *, details: bool) -> dict:
    from agent_context_substrate.conversation_index import conversation_index_path, refresh_conversation_index
    from agent_context_substrate.retrieval import expand_hit, search_knowledge
    from agent_context_substrate.search_index import fts5_trigram_available, index_status, rebuild_search_index

    roots, message_ids = finalize_sessions(data["sessions"], work)
    sessions = {row["id"]: row for row in data["sessions"]}
    assistant_refs = frozenset((thread, mid) for (thread, _), mid in message_ids.items())
    if any(route != "knowledge-lexical" for route in routes) and not fts5_trigram_available():
        raise RuntimeError("SQLite FTS5 with trigram support is required for hybrid and conversation routes")
    index_documents = None
    if "knowledge-hybrid" in routes:
        index = rebuild_search_index(**roots)
        index_documents = getattr(index, "documents", None)
        if index_status(**roots) != "fresh":
            raise RuntimeError("The knowledge index is stale; hybrid search would fall back to lexical")
    passage_ids = None
    if "conversation" in routes:
        refresh_conversation_index(roots["project_root"])
        passage_ids = conversation_passage_ids(conversation_index_path(roots["project_root"]))

    reports = {}
    for route in routes:
        rows, timings, drift = [], [], []
        for query in data["questions"]:
            hits = []
            for repetition in range(repeats):
                start = perf_counter()
                result = search_knowledge(query["text"], limit=LIMIT, **roots, **ROUTES[route])
                timings.append((perf_counter() - start) * 1_000)
                if repetition == 0:
                    hits = result
                elif [hit.to_dict() for hit in hits] != [hit.to_dict() for hit in result]:
                    drift.append(query["id"])
            opened = []
            for hit in hits[:LIMIT]:
                detail = expand_hit(hit.hit_id, **roots)
                opened.append(
                    conversation_evidence(detail, sessions, message_ids, passage_ids)
                    if route == "conversation" else knowledge_evidence(hit, detail, assistant_refs)
                )
            rows.append(score_question(query, hits, opened, message_ids))
        categories = sorted({row["category"] for row in rows})
        sorted_latency = sorted(timings)
        report = {
            surface: {
                "overall": summarize(rows, surface),
                "categories": {
                    category: summarize([row for row in rows if row["category"] == category], surface)
                    for category in categories
                },
            }
            for surface in ("preview", "selected")
        }
        report["latency_ms"] = {
            "searches": len(timings), "p50": round(median(timings), 3),
            "p95": round(sorted_latency[ceil(0.95 * len(sorted_latency)) - 1], 3),
        }
        report["differing_repeat_query_ids"] = sorted(set(drift))
        if route == "knowledge-hybrid":
            report["fts_index"] = {"documents": index_documents}
            if index_documents == 0:
                report["fts_index"]["limitation"] = "The empty full-text index supplied no candidates."
            elif index_documents is None:
                report["fts_index"]["limitation"] = "This build did not report its full-text index document count."
        if details:
            report["questions"] = rows
        reports[route] = report
    return reports


def check_evidence(routes: dict, *, repeats: int) -> dict[str, list[str]]:
    """Absolute retrieval checks only. A gain or a latency needs a separate baseline."""
    failures = {}
    for route, report in routes.items():
        issues = []
        if repeats < 2 or report["differing_repeat_query_ids"]:
            issues.append("repeatability")
        for surface in ("selected", "preview"):
            stats = report[surface]["overall"]
            recall = stats["recall_at_5"]
            if not recall["denominator"] or recall["numerator"] * 10 < 7 * recall["denominator"]:
                issues.append(f"{surface}.recall_at_5")
            for key in ("labelled_conflict_at_5", "unavailable_nonempty_without_acknowledgement"):
                if not stats[key]["denominator"] or stats[key]["numerator"]:
                    issues.append(f"{surface}.{key}")
        if issues:
            failures[route] = issues
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--expect-sha256", help="Refuse a fixture whose bytes differ from this hash")
    parser.add_argument("--opaque-session-ids", action="store_true",
                        help="Replace fixture session IDs and their evidence references with stable opaque UUIDs")
    parser.add_argument("--wheel", type=Path, help="Use one locally built wheel in a fresh Python process")
    parser.add_argument("--expect-wheel-sha256", help="Check the wheel before importing it")
    parser.add_argument("--routes", choices=ROUTES, nargs="+", default=list(ROUTES))
    parser.add_argument("--repeats", type=int, default=2, help="Search repeats per question, for timing and determinism")
    parser.add_argument("--details", action="store_true", help="Include per-question evidence ranks")
    parser.add_argument("--require-thresholds", action="store_true",
                        help="Require reproducible evidence, >=70%% recall, no labelled conflict or unsupported return")
    parser.add_argument("--output", type=Path, help="Write the JSON report to a file")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    data, fingerprint = load_fixture(args.fixture)
    if args.expect_sha256 and fingerprint != args.expect_sha256.lower():
        parser.error("Fixture SHA-256 mismatch")
    wheel_hash = None
    if args.expect_wheel_sha256 and args.wheel is None:
        parser.error("--expect-wheel-sha256 requires --wheel")
    if args.wheel is not None:
        wheel = args.wheel.resolve(strict=True)
        if wheel.suffix != ".whl" or "agent_context_substrate" in sys.modules:
            parser.error("Specify a .whl in a clean interpreter")
        wheel_hash = sha256(wheel.read_bytes()).hexdigest()
        if args.expect_wheel_sha256 and wheel_hash != args.expect_wheel_sha256.casefold():
            parser.error("Wheel SHA-256 mismatch")
        sys.path.insert(0, str(wheel))
        import agent_context_substrate

        if not Path(agent_context_substrate.__file__).is_relative_to(wheel):
            parser.error("Package was not loaded from the specified wheel")
    if args.opaque_session_ids:
        data = with_opaque_session_ids(data)
    with TemporaryDirectory(prefix="acs-independent-recall-") as tmp:
        results = evaluate(data, Path(tmp), args.routes, args.repeats, details=args.details)
    failures = check_evidence(results, repeats=args.repeats)
    report = {
        "fixture_sha256": fingerprint, "wheel_sha256": wheel_hash,
        "session_id_mode": "opaque-uuid5-v1" if args.opaque_session_ids else "fixture",
        "failed_or_unmeasured_checks": failures,
        "summary_mode": "heuristic", "limit": LIMIT, "repeats": args.repeats,
        "questions": len(data["questions"]), "sessions": len(data["sessions"]),
        "untitled_sessions": sum(not row.get("title", "").strip() for row in data["sessions"]),
        "workspaces": len({row["workspace"] for row in data["sessions"]}), "routes": results,
    }
    emitted = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(emitted, encoding="utf-8")
    else:
        print(emitted, end="")
    return int(bool(args.require_thresholds and failures)
               or any(row["differing_repeat_query_ids"] for row in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
