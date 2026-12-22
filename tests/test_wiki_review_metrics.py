import argparse
import csv
from datetime import datetime, timedelta, timezone
import json

import pytest

from agent_context_substrate.quality_review import prepare_wiki_comparison, score_wiki_comparison, WIKI_FIELDS
from agent_context_substrate.wiki_review_metrics import record_review_event, review_report, is_transient_judge_error
from agent_context_substrate.commands.wiki_review import register_wiki_review_command, handle_wiki_review_command
from agent_context_substrate.token_budget import BudgetExceeded


def test_review_intervals_and_effort_separate_paths(tmp_path):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    record_review_event(
        tmp_path,
        item_id="topic",
        path_kind="compile",
        reason="judge_failure",
        now=start,
        retry_outcome="exhausted",
        retry_count=2,
    )
    record_review_event(
        tmp_path,
        item_id="topic",
        path_kind="compile",
        reason="insufficient_evidence",
        now=start + timedelta(days=1),
        human_edit_seconds=20,
    )
    record_review_event(
        tmp_path,
        item_id="topic",
        path_kind="compile",
        reason="insufficient_evidence",
        now=start + timedelta(days=2),
        status="resolved",
        human_edit_seconds=10,
    )
    record_review_event(tmp_path, item_id="topic", path_kind="patch", reason="human_edit_conflict", now=start)
    result = review_report(tmp_path, now=start + timedelta(days=3))["paths"]
    assert result["compile"]["waiting_days_total"] == 2
    assert result["compile"]["waiting"] == 0
    assert result["compile"]["human_edit_seconds"] == 30
    assert result["compile"]["retry_count"] == 2
    assert result["patch"]["waiting_days_total"] == 3


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf")])
def test_invalid_effort_rejected(tmp_path, seconds):
    with pytest.raises(ValueError):
        record_review_event(tmp_path, item_id="a", path_kind="patch", reason="other", human_edit_seconds=seconds)


def test_transient_errors_only():
    assert is_transient_judge_error(TimeoutError())
    assert is_transient_judge_error(RuntimeError("CLI timed out"))
    assert not is_transient_judge_error(ValueError("invalid schema"))
    assert not is_transient_judge_error(RuntimeError("authentication failed"))
    assert not is_transient_judge_error(RuntimeError("budget exceeded"))
    assert not is_transient_judge_error(BudgetExceeded("timed out waiting for budget"))


def _comparison(tmp_path):
    before, after, output = (tmp_path / name for name in ("before", "after", "private"))
    for folder in (before, after):
        folder.mkdir()
        for i in range(12):
            (folder / f"topic-{i}.md").write_text(f"Claim {i} [source](evidence-{i}.md)\n", encoding="utf-8")
    prepare_wiki_comparison(before, after, output, seed="test")
    return before, after, output


def test_paired_sheets_require_real_scores_and_evidence(tmp_path):
    _, _, output = _comparison(tmp_path)
    assert not score_wiki_comparison(output)["acceptance_passed"]
    with (output / "wiki-paired.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 20
    for row in rows:
        row.update(dict(zip(WIKI_FIELDS, [20, 19, 4, 4, 4, 4, 4, 0, 0])))
        row["evidence_refs"] = "source excerpt checked by reviewer"
    with (output / "wiki-paired.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    result = score_wiki_comparison(output)
    assert result["paired_reviewed"] == 10
    assert result["acceptance_passed"]
    assert result["delta"]["claim_support"] == 0
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    (output / manifest["samples"][0]["before"]["snapshot"]).write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="snapshot changed"):
        score_wiki_comparison(output)


def test_cli_report_empty(tmp_path, capsys):
    parser = argparse.ArgumentParser()
    register_wiki_review_command(
        parser.add_subparsers(dest="command"), add_project_root_argument=lambda p: p.add_argument("--project-root")
    )
    args = parser.parse_args(["wiki-review", "--project-root", str(tmp_path)])
    assert handle_wiki_review_command(args=args) == 0
    assert json.loads(capsys.readouterr().out)["paths"]["patch"]["items"] == 0
