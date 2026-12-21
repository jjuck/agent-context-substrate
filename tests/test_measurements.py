from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.codex_setup import doctor_codex
from agent_context_substrate.quality_review import prepare_review, score_review


def test_registration_failure_is_visible_without_queue(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    kwargs = dict(project_root=tmp_path, codex_home=tmp_path / "home", wiki_root=tmp_path / "wiki")
    assert doctor_codex(**kwargs).checks["codex_stop_trace"] == "ok"
    log = tmp_path / "data/index/codex_hook_events.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        json.dumps(
            {
                "hook_event_name": "Stop",
                "status": "failed",
                "timestamp": "2025-01-01T00:00:00Z",
                "detail": "ACS Codex enqueue hook failed: cannot decode private text",
            }
        ),
        encoding="utf-8",
    )
    report = doctor_codex(**kwargs)
    assert not report.ok
    assert report.checks["codex_stop_trace"] == "warn"
    assert "pre_enqueue_failure_count=1" in " ".join(report.messages)
    assert main(["health", "--project-root", str(tmp_path), "--fail-on-warn", "--json"]) == 1
    out = capsys.readouterr().out
    assert "private text" not in out
    assert json.loads(out)["hooks"]["codex"]["warning_count"] == 1
    assert not (log.parent / "codex_jobs.sqlite3").exists()


def test_trace_window_excludes_skips_and_reports_missing_receipt(tmp_path, capsys):
    log = tmp_path / "events.jsonl"
    events = [
        {"hook_event_name": "Stop", "trace_id": str(i), "status": status, "timestamp": "2025-01-01T00:00:00Z"}
        for i, status in enumerate(["received", "failed", "skipped"])
    ]
    log.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    args = ["hook-traces", "--project-root", str(tmp_path), "--event-log", str(log)]
    assert main([*args, "--limit", "1"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [t["trace_id"] for t in report["traces"]] == ["1"]
    assert report["window"]["completed_with_artifacts"] == 0
    assert main([*args, "--trace-id", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["traces"][0]["warning"]


def test_token_usage_missing_is_not_zero(tmp_path, capsys):
    path = tmp_path / "usage.jsonl"
    with pytest.raises(SystemExit, match="existing"):
        main(["token-usage", "--path", str(path)])
    path.write_text(json.dumps({"kind": "llm_attempt", "schema_version": 1, "model": "test"}), encoding="utf-8")
    assert main(["token-usage", "--path", str(path)]) == 0
    row = json.loads(capsys.readouterr().out)["groups"][0]
    assert row["unmetered_rate"] == 1 and row["input_tokens"] is None


def _seed(root: Path, wiki: Path):
    index = root / "data/index"
    index.mkdir(parents=True)
    exports = root / "data/exports"
    (exports / "summaries").mkdir(parents=True)
    wiki.mkdir()
    (wiki / "index.md").write_text("system", encoding="utf-8")
    (wiki / "=unsafe.md").write_text("private wiki", encoding="utf-8")
    records = {}
    for i, state in enumerate(["completed", "active", "blocked", "unknown"] * 2):
        session = f"s{i}"
        raw = exports / f"{session}.json"
        raw.with_suffix(".json.gz").write_bytes(gzip.compress(b"private raw"))
        records[session] = {
            "status": "completed",
            "session_id": session,
            "artifact_paths": {"raw_export_path": str(raw)},
        }
        (exports / "summaries" / f"{session}-unit-v2.json").write_text(
            json.dumps({"session_id": session, "state": state}), encoding="utf-8"
        )
    (index / "session_ledger.json").write_text(json.dumps({"session_finalize": records}), encoding="utf-8")


def test_private_review_determinism_and_partial_scores(tmp_path):
    root, wiki, review = tmp_path / "project", tmp_path / "wiki", tmp_path / "private"
    _seed(root, wiki)
    report = tmp_path / "eval.json"
    report.write_text(json.dumps({"per_query": [{"id": "q", "category": "unanswerable"}]}), encoding="utf-8")

    def generate(out):
        prepare_review(root, wiki, out, seed="s", sessions=4, topics=1, retrieval_report=report)
        return (out / "manifest.json").read_text(encoding="utf-8")

    text = generate(review)
    assert text == generate(tmp_path / "other")
    assert "private raw" not in text and "private wiki" not in text
    assert len({s["stratum"] for s in json.loads(text)["samples"]["summary"]}) == 4
    assert score_review(review)["summary"]["decision_recall"]["value"] is None
    with pytest.raises(FileExistsError):
        generate(review)
    with pytest.raises(ValueError, match="private"):
        generate(root / "wrong")
    for kind, values in (
        ("summary", ["active", 4, 3, 2, 1, 0, 0]),
        ("wiki", [3, 2, 4, 5, 5, 5, 4, 0, 0]),
        ("answers", [1]),
    ):
        path = review / f"{kind}.csv"
        assert "=unsafe" not in path.read_text(encoding="utf-8")
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        rows[1][1:-1] = values
        with path.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(rows)
    results = score_review(review)
    assert results["summary"]["decision_recall"]["value"] == 0.75
    assert results["summary"]["next_step_miss"]["numerator"] == 1
    assert results["wiki"]["claim_support"]["denominator"] == 3
    assert results["answers"]["wrong_confirmation"]["value"] == 1
    (review / "wiki.csv").write_text("id,claims\nwiki-001,2\n", encoding="utf-8")
    with pytest.raises((KeyError, ValueError)):
        score_review(review)
