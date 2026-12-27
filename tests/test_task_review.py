from __future__ import annotations

import csv
import json

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.task_review import prepare_tasks, score_tasks


def _read(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))


def _write(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows(rows)


@pytest.fixture
def sheet(tmp_path):
    root = tmp_path / "project"
    path = tmp_path / "private" / "ui-tasks.csv"
    prepare_tasks(root, path.parent)
    return root, path


def _all_graded(path, *, baseline="0.10", ui="0.07"):
    rows = _read(path)
    for row in rows[1:]:
        row[3:7] = [baseline, "correct", ui, "correct"]
    return rows


def test_cli_creates_ten_paired_tasks_and_accepts_exact_median_boundary(tmp_path, capsys):
    directory, root = tmp_path / "private", tmp_path / "project"
    path = directory / "ui-tasks.csv"
    project = ["--project-root", str(root)]
    assert main(["quality-review", "prepare-tasks", *project, "--output", str(directory)]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"] == 10
    assert list(directory.iterdir()) == [path]
    rows = _read(path)
    assert [row[0] for row in rows[1:]] == [f"task-{i:02d}" for i in range(1, 11)]
    assert [row[2] for row in rows[1:]] == ["cli_obsidian", "ui"] * 5
    assert all(not any(row[3:]) for row in rows[1:])

    empty = score_tasks(root, directory)
    assert empty["pairs"]["graded"] == 0
    assert empty["median_reduction_percent"] is None
    assert empty["acceptance"]["status"] == "insufficient_evidence"

    rows = _all_graded(path)
    rows[1][3] = "100"
    rows[2][5] = "200"
    _write(path, [rows[0], *reversed(rows[1:])])
    original = path.read_bytes()
    assert main(["quality-review", "score-tasks", *project, "--directory", str(directory)]) == 0
    assert path.read_bytes() == original
    report = json.loads(capsys.readouterr().out)
    assert report["methods"]["cli_obsidian"]["median_seconds"] == 0.10
    assert report["methods"]["ui"]["median_seconds"] == 0.07
    assert report["median_reduction_percent"] == 30
    assert report["acceptance"]["status"] == "passed"
    assert report["review_provenance"]["status"] == "unverified"


@pytest.mark.parametrize("failure", ["slow", "incorrect"])
def test_score_requires_reduction_and_no_increase_in_wrong_judgments(sheet, failure):
    root, path = sheet
    rows = _all_graded(path, baseline="100", ui="70.01" if failure == "slow" else "50")
    if failure == "incorrect":
        rows[1][6] = "incorrect"
    _write(path, rows)
    report = score_tasks(root, path.parent)
    assert report["acceptance"]["status"] == "failed"
    assert report["acceptance"]["checks"]["median_time_reduction"] is (failure != "slow")
    assert report["acceptance"]["checks"]["incorrect_count_not_increased"] is (failure != "incorrect")
    assert report["methods"]["ui"]["incorrect"] == (1 if failure == "incorrect" else 0)
    assert report["total_errors_increased"] is (failure == "incorrect")


@pytest.mark.parametrize("missing", ["row", "outcome", "time", "omitted"])
def test_incomplete_pairs_cannot_pass(sheet, missing):
    root, path = sheet
    rows = _all_graded(path, baseline="100", ui="60")
    if missing == "row":
        rows.pop(1)
    elif missing == "outcome":
        rows[1][6] = ""
    elif missing == "time":
        rows[1][5] = ""
    else:
        rows[1][3] = "10000"
        for row in rows[2:7]:
            row[3] = "30"
        rows[1][5:7] = ["0.01", "omitted"]
    _write(path, rows)
    report = score_tasks(root, path.parent)
    assert report["pairs"]["timed_submissions"] == 9
    assert report["acceptance"]["status"] == "insufficient_evidence"
    assert report["acceptance"]["checks"]["median_time_reduction"] is None
    assert report["methods"]["ui"]["median_seconds"] == 60
    assert report["methods"]["ui"]["omitted"] == (1 if missing == "omitted" else 0)
    if missing == "omitted":
        assert report["methods"]["cli_obsidian"]["median_seconds"] == 30
        assert report["methods"]["ui"]["incorrect"] == 0
        assert report["methods"]["ui"]["total_errors"] == 1
        assert report["total_errors_increased"] is True


@pytest.mark.parametrize("bad_value", ["0", "-1", "NaN", "inf", "not a number", "1e1000", "1e-1000"])
def test_invalid_seconds_are_refused(sheet, bad_value):
    root, path = sheet
    rows = _all_graded(path)
    rows[1][3] = bad_value
    _write(path, rows)
    with pytest.raises(ValueError, match="task-01 cli_obsidian seconds must be finite and positive"):
        score_tasks(root, path.parent)


@pytest.mark.parametrize(
    "column, value, message",
    [
        (0, "task-99", "unknown or duplicate task review ID"),
        (0, "task-02", "unknown or duplicate task review ID"),
        (6, "pass", "outcome must be correct, incorrect, or omitted"),
    ],
)
def test_invalid_ids_and_ambiguous_outcomes_are_refused(sheet, column, value, message):
    root, path = sheet
    rows = _all_graded(path)
    rows[1][column] = value
    _write(path, rows)
    with pytest.raises(ValueError, match=message):
        score_tasks(root, path.parent)


def test_task_ids_cannot_be_reused_for_a_single_easy_task(sheet):
    root, path = sheet
    rows = _all_graded(path)
    for row in rows[2:]:
        row[1] = rows[1][1]
    _write(path, rows)
    with pytest.raises(ValueError, match="changed task: task-02"):
        score_tasks(root, path.parent)


def test_review_paths_are_private_and_existing_csv_is_preserved(sheet):
    root, path = sheet
    with pytest.raises(ValueError, match="outside the project"):
        prepare_tasks(root, root / "review")
    with pytest.raises(ValueError, match="outside the project"):
        score_tasks(root, root / "review")
    assert not root.exists()
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        prepare_tasks(root, path.parent)
    assert path.read_bytes() == original
