from __future__ import annotations

from pathlib import Path
import json

from agent_context_substrate.retrieval_eval import run_retrieval_eval
from agent_context_substrate.retrieval_eval_pairs import build_session_pair_queries, first_user_request
from agent_context_substrate.retrieval_types import RetrievalHit


def _session(root: Path, session_id: str, *, cwd: str, start: str, end: str, messages: list[str]) -> dict[str, object]:
    raw = root / "data" / "exports" / "raw" / "claude" / f"{session_id}.json"
    packet = root / "data" / "exports" / "context_packets" / f"{session_id}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    packet.parent.mkdir(parents=True, exist_ok=True)
    packet.write_text("{}", encoding="utf-8")
    raw.write_text(
        json.dumps(
            {
                "session": {"id": session_id, "source": "claude-code", "cwd": cwd, "started_at": start, "ended_at": end},
                "messages": [{"id": index, "role": "user", "content": text} for index, text in enumerate(messages, 1)],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "session_id": session_id,
        "status": "completed",
        "updated_at": end,
        "artifact_paths": {"raw_export_path": str(raw), "packet_json_path": str(packet)},
    }


SID = {name: f"{index:08d}-0000-4000-8000-000000000000" for index, name in enumerate("abcdef", start=1)}


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "acs"
    records = [
        _session(root, SID["a"], cwd="/work/repo", start="2026-12-01T09:00:00Z", end="2026-12-01T10:00:00Z",
                 messages=["Add a SessionStart hook for recovery briefs", "Also add tests for it"]),
        _session(root, SID["b"], cwd="/work/repo", start="2026-12-02T09:00:00Z", end="2026-12-02T10:00:00Z",
                 messages=["<environment_context>ignored</environment_context>", "ok", "Now wire the hook into the plugin", "Then update the docs please"]),
        # A fork of b: same first request, so the (b, c) pair is skipped.
        _session(root, SID["c"], cwd="/work/repo", start="2026-12-03T09:00:00Z", end="2026-12-03T10:00:00Z",
                 messages=["Now wire the hook into the plugin", "and a second request"]),
        # A one-shot scripted run right after c: no back-and-forth, so no pair.
        _session(root, SID["f"], cwd="/work/repo", start="2026-12-03T11:00:00Z", end="2026-12-03T11:01:00Z",
                 messages=["Reply with exactly: SMOKE_OK", "Reply with exactly: SMOKE_OK"]),
        _session(root, SID["d"], cwd="/other", start="2026-12-01T12:00:00Z", end="2026-12-01T13:00:00Z",
                 messages=["Unrelated other workspace task", "continue with it"]),
        # More than 14 days after d: no pair.
        _session(root, SID["e"], cwd="/other", start="2026-12-30T12:00:00Z", end="2026-12-30T13:00:00Z",
                 messages=["Much later follow-up", "and more"]),
    ]
    ledger = root / "data" / "index" / "session_ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"session_finalize": {r["session_id"]: r for r in records}}), encoding="utf-8")
    return root


def test_build_session_pair_queries_pairs_consecutive_sessions(tmp_path: Path) -> None:
    root = _project(tmp_path)

    queries = build_session_pair_queries(root)

    assert queries == [
        {
            "id": f"pair-{SID['b']}",
            "category": "next_session_claude_code",
            "query": "Now wire the hook into the plugin",
            "expected_sessions": [SID["a"]],
            "before": "2026-12-02T09:00:00+00:00",
        }
    ]
    assert first_user_request(root / "missing.json") == ""


def test_live_eval_scores_sessions_and_drops_hits_from_later_sessions(tmp_path: Path) -> None:
    root = _project(tmp_path)
    queries_path = tmp_path / "pairs.jsonl"
    queries_path.write_text("".join(json.dumps(q) + "\n" for q in build_session_pair_queries(root)), encoding="utf-8")

    def hit(session: str) -> RetrievalHit:
        return RetrievalHit(
            hit_id=f"packet:{session}", source_type="packet", source_path="", title="", snippet="", score=1.0,
            provenance=[f"claude-session:{session}#messages=1"],
        )

    def search(query: str, **kwargs: object) -> list[RetrievalHit]:
        # b (the querying session itself) and c (later) come first and must not count.
        return [hit(SID["b"]), hit(SID["c"]), hit(SID["d"]), hit(SID["a"])]

    report = run_retrieval_eval(root, search=search, queries_path=queries_path, live=True, wiki_root=tmp_path / "wiki", repeats=1)

    assert report["answerable"] == 1
    assert report["recall@5"] == 1.0
    assert report["mrr"] == 0.5  # d (an earlier, other-workspace session) still ranks first
