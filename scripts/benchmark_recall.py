"""Time conversation retrieval on generated data, alternating builds on the same computer.

Pass local source directories or trusted wheels. Each process owns its own disposable
index. Measurements include the regular check for newly finalized conversations.
Optionally supply a fixed synthetic session fixture to exercise real workspace
grouping and Korean questions in the same interleaved comparison.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import math
from multiprocessing import get_context
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
from time import perf_counter_ns


QUERIES = (
    "What is the current Orion CLI log flush p95 in ms?",
    "Compare Orion log flush p95 in ms on CLI and desktop",
    "Orion 운영 타임아웃은 몇 초야?",
    "Orion 스테이징 p99 지연은 몇 ms야?",
    "Orion 업로드 재시도 정책을 바꾼 이유는?",
    "What remains after the queue migration?",
    "현재 Orion 데이터 검증 결과는 몇 건 중 몇 건이야?",
)


def populate(root: Path) -> None:
    raw = root / "data/exports/raw"
    raw.mkdir(parents=True)
    ledger = {}
    for session in range(20):
        name = f"run-{session:02d}"
        date = f"2026-04-{session + 1:02d}"
        messages = []
        for turn in range(24):
            number = 20 + session + turn
            client = ("desktop", "CLI")[turn % 2]
            tier = ("운영", "스테이징")[session % 2]
            request, answer = (
                (f"Measure Orion {client} latency.", f"Orion {client} log flush p95 is {number} ms. "
                 "The buffer stayed below capacity throughout the run."),
                (f"Orion {tier} 타임아웃 점검", f"Orion {tier} 타임아웃은 {number}초입니다. 지연 상한은 바꾸지 않았습니다."),
                ("Orion 업로드 재시도 정책 확인", f"업로드 실패가 {number}건이어서 재시도 횟수를 줄였습니다."),
                ("Continue the queue migration", f"Moved {number} queues. Next step is to drain the old workers."),
                ("Orion 데이터 검증 결과", f"Orion 데이터 검증에서 {number}건 중 {number - 1}건이 통과했습니다."),
            )[turn % 5]
            for role, body in (("user", request), ("assistant", answer)):
                messages.append({
                    "id": len(messages) + 1, "role": role, "content": f"{body} [run-{turn}]",
                    "timestamp": f"{date}T12:{len(messages):02d}:00Z",
                })
        path = raw / f"{name}.json"
        payload = {"session": {"id": name, "title": "Orion release review"}, "messages": messages}
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        ledger[name] = {
            "session_id": name, "status": "completed", "updated_at": date, "artifact_paths": {"raw_export_path": str(path)},
        }
    index = root / "data/index"
    index.mkdir()
    (index / "session_ledger.json").write_text(json.dumps({"session_finalize": ledger}), encoding="utf-8")


def worker(build: Path, connection, fixture: dict | None, queries: tuple[str, ...]) -> None:
    sys.path.insert(0, str(build))
    from agent_context_substrate import conversation_index as index

    if build not in Path(index.__file__).parents or not index.fts5_trigram_available():
        raise RuntimeError("The selected package and SQLite FTS5 trigram support are required")
    with connection, tempfile.TemporaryDirectory(prefix="acs-recall-") as tmp:
        root = Path(tmp)
        if fixture:
            from evaluate_independent_recall import finalize_sessions

            roots, _ = finalize_sessions(fixture["sessions"], root)
            root = roots["project_root"]
        else:
            populate(root)
        status = index.refresh_conversation_index(root)
        if not status.passages or (not fixture and status.passages != 960):
            raise RuntimeError(f"Unexpected index contents: {status}")
        for query in queries:
            index.search_conversations(query, project_root=root)
        connection.send((status.sessions, status.passages))
        while (task := connection.recv()) is not None:
            query, cold = task
            if cold:
                index.conversation_index_path(root).unlink()
            start = perf_counter_ns()
            index.search_conversations(query, project_root=root)
            connection.send((perf_counter_ns() - start) / 1e6)


def measure(
    builds: dict[str, Path], warm: int, cold: int, *, fixture: dict | None = None,
) -> dict:
    ctx = get_context("spawn")
    queries = tuple(row["text"] for row in fixture["questions"]) if fixture else QUERIES
    with ExitStack() as stack:
        channels = {}
        contents = set()
        for name, build in builds.items():
            parent, child = ctx.Pipe()
            process = ctx.Process(target=worker, args=(build.resolve(), child, fixture, queries))
            process.start()
            child.close()
            stack.callback(process.join)
            stack.enter_context(parent)
            contents.add(parent.recv())
            stack.callback(parent.send, None)
            channels[name] = parent
        if len(contents) != 1:
            raise RuntimeError("Different index sizes across builds")
        sessions, passages = contents.pop()
        report = {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version, "sessions": sessions,
                  "passages": passages, "queries": len(queries)}
        for label, repeats in (("rebuild", cold), ("warm", warm)):
            if not repeats:
                continue
            values = {name: [] for name in channels}
            for i in range(repeats):
                for j, query in enumerate(queries):
                    order = list(channels) if (i + j) % 2 == 0 else list(reversed(channels))
                    for name in order:
                        channels[name].send((query, label == "rebuild"))
                        values[name].append(channels[name].recv())
            report[label] = {}
            for name, samples in values.items():
                report[label][name] = {
                    "n": len(samples), "p50_ms": round(statistics.median(samples), 3),
                    "p95_ms": round(sorted(samples)[math.ceil(len(samples) * .95) - 1], 3),
                    "per_query_median_ms": [round(statistics.median(samples[j::len(queries)]), 3)
                                            for j in range(len(queries))],
                }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--fixture", type=Path, help="Trusted synthetic evaluate_independent_recall JSON")
    parser.add_argument("--expect-sha256", help="Require this fixture SHA-256")
    parser.add_argument("--candidate", type=Path, default=Path(__file__).resolve().parents[1] / "src")
    parser.add_argument("--warm", type=int, default=72)
    parser.add_argument("--cold", type=int, default=8)
    args = parser.parse_args()
    if args.warm < 1 or args.cold < 0:
        parser.error("warm must be positive and cold cannot be negative")
    builds = {"baseline": args.baseline} if args.baseline else {}
    builds["candidate"] = args.candidate
    fixture = None
    if args.fixture:
        # Also available to the spawned workers when launched with python -I.
        sys.path.append(str(Path(__file__).resolve().parent))
        from evaluate_independent_recall import load_fixture

        fixture, sha = load_fixture(args.fixture)
        if args.expect_sha256 and sha != args.expect_sha256.casefold():
            parser.error("fixture SHA-256 mismatch")
    elif args.expect_sha256:
        parser.error("--expect-sha256 requires --fixture")
    results = measure(builds, args.warm, args.cold, fixture=fixture)
    if fixture:
        results["fixture_sha256"] = sha
    print(json.dumps(results, indent=2))
