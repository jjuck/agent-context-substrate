"""Offline comparison of paired task timings and reviewer outcomes."""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median
from typing import Any

from .quality_review import _acceptance, _review_provenance, _review_rows

TASKS = (
    "진행 중인 작업과 차단된 작업을 구분한다.",
    "마지막 검증 통과 시각과 해당 근거를 찾는다.",
    "특정 결정을 뒷받침하는 메시지 ID를 찾는다.",
    "두 작업이 공유하는 구간과 의존 관계를 확인한다.",
    "교체된 구간과 현재 구간을 구분한다.",
    "수집이 실패한 단계와 사유를 찾는다.",
    "대기·재시도와 조회 불가 상태를 구분한다.",
    "현재 문서와 제안 내용이 다른 부분을 찾는다.",
    "정정의 영향을 받는 문서와 섹션을 찾는다.",
    "미계측 모델과 예산 소진 단계를 찾는다.",
)
TASK_IDS = tuple(f"task-{number:02d}" for number in range(1, len(TASKS) + 1))
METHODS = ("cli_obsidian", "ui")
OUTCOMES = ("correct", "incorrect", "omitted")
MIN_REDUCTION_PERCENT = 30
SHEET_NAME = "ui-tasks"
RATING_COLUMNS = tuple(f"{method}_{field}" for method in METHODS for field in ("seconds", "outcome"))


def _private_directory(project_root: Path, directory: Path) -> Path:
    directory = directory.expanduser().resolve()
    if directory.is_relative_to(project_root.expanduser().resolve()):
        raise ValueError("choose a private task review directory outside the project")
    return directory


def prepare_tasks(project_root: Path, output: Path) -> dict[str, int | str]:
    output = _private_directory(project_root, output)
    output.mkdir(parents=True, exist_ok=False)
    filename = f"{SHEET_NAME}.csv"
    with (output / filename).open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "task", "suggested_first", *RATING_COLUMNS, "notes"])
        for index, (task_id, task) in enumerate(zip(TASK_IDS, TASKS, strict=True)):
            writer.writerow([task_id, task, METHODS[index % len(METHODS)], *([""] * (len(RATING_COLUMNS) + 1))])
    return {"tasks": len(TASK_IDS), "sheet": filename, "review_provenance": "unverified"}


@dataclass(frozen=True)
class _Attempt:
    seconds: Decimal | None
    outcome: str


def _attempt(row: dict[str, str], method: str) -> _Attempt:
    seconds = None
    raw_seconds, outcome = row[f"{method}_seconds"], row[f"{method}_outcome"]
    if raw_seconds:
        try:
            seconds = Decimal(raw_seconds)
            numeric_seconds = float(seconds)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"{row['id']} {method} seconds must be finite and positive") from exc
        if not math.isfinite(numeric_seconds) or numeric_seconds <= 0:
            raise ValueError(f"{row['id']} {method} seconds must be finite and positive")
    if outcome and outcome not in OUTCOMES:
        raise ValueError(f"{row['id']} {method} outcome must be correct, incorrect, or omitted")
    return _Attempt(seconds, outcome)


def _reported_number(value: Decimal | None) -> float | None:
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("task timing result exceeds the supported numeric range")
    return number


def score_tasks(project_root: Path, directory: Path) -> dict[str, Any]:
    directory = _private_directory(project_root, directory)
    pairs = {}
    tasks = dict(zip(TASK_IDS, TASKS, strict=True))
    for row in _review_rows(directory, SHEET_NAME, ("id", "task", *RATING_COLUMNS)):
        task_id = row["id"]
        if task_id in pairs or tasks.get(task_id) != row["task"]:
            raise ValueError(f"unknown or duplicate task review ID or changed task: {task_id}")
        pairs[task_id] = {method: _attempt(row, method) for method in METHODS}

    graded = {task_id for task_id, attempts in pairs.items() if all(a.outcome for a in attempts.values())}
    timed_submissions = {
        task_id for task_id in graded
        if all(a.seconds is not None and a.outcome != "omitted" for a in pairs[task_id].values())
    }
    counts = {}
    medians = {}
    for method in METHODS:
        outcomes = [pairs[task_id][method].outcome for task_id in graded]
        counts[method] = {outcome: outcomes.count(outcome) for outcome in OUTCOMES}
        counts[method]["total_errors"] = counts[method]["incorrect"] + counts[method]["omitted"]
        medians[method] = (
            median(pairs[task_id][method].seconds for task_id in timed_submissions) if timed_submissions else None
        )
    baseline, ui = (medians[method] for method in METHODS)
    reduction = (baseline - ui) / baseline * 100 if baseline is not None and ui is not None else None
    all_graded = len(graded) == len(TASK_IDS)
    all_timed = len(timed_submissions) == len(TASK_IDS)
    return {
        "review_provenance": _review_provenance(),
        "pairs": {
            "required": len(TASK_IDS),
            "present": len(pairs),
            "graded": len(graded),
            "timed_submissions": len(timed_submissions),
            "missing_ids": sorted(set(TASK_IDS) - pairs.keys()),
            "ungraded_ids": sorted(pairs.keys() - graded),
            "untimed_or_omitted_ids": sorted(graded - timed_submissions),
        },
        "methods": {
            method: {"median_seconds": _reported_number(medians[method]), **counts[method]} for method in METHODS
        },
        "median_reduction_percent": _reported_number(reduction),
        "total_errors_increased": (
            counts["ui"]["total_errors"] > counts["cli_obsidian"]["total_errors"] if all_graded else None
        ),
        "acceptance": _acceptance(
            {
                "all_tasks_present": len(pairs) == len(TASK_IDS),
                "all_tasks_graded": all_graded,
                "all_tasks_submitted_and_timed": all_timed,
            },
            {
                "median_time_reduction": reduction >= MIN_REDUCTION_PERCENT if all_timed else None,
                "incorrect_count_not_increased": (
                    counts["ui"]["incorrect"] <= counts["cli_obsidian"]["incorrect"] if all_graded else None
                ),
            },
        ),
    }
