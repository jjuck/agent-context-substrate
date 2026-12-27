"""Read-only health metrics for a project's generated ACS artifacts.

``collect_health`` walks ``<project_root>/data`` and reports the numbers that
say whether the substrate is doing its job: recovery-brief quality, summary
backends, the promotion and wiki-patch review backlog, write-judge outcomes,
durable job state and storage. Nothing here writes or locks anything.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
import json
import sqlite3

from .paths import HarnessPaths
from .hook_trace import summarize_hook_traces

HEALTH_SCHEMA_VERSION = 1

# Job databases written by the Codex and Claude Code Stop-hook queues (both use the codex_jobs table).
JOB_DATABASES = {"codex": "codex_jobs.sqlite3", "claude": "claude_jobs.sqlite3"}


@dataclass(frozen=True)
class HealthTarget:
    """A goal for one metric: ``value <= limit`` (or ``>=`` when ``higher_is_better``)."""

    metric: str
    limit: float
    higher_is_better: bool = False

    def evaluate(self, value: float | None) -> str:
        if value is None:
            return "unknown"
        passed = value >= self.limit if self.higher_is_better else value <= self.limit
        return "ok" if passed else "warn"


DEFAULT_TARGETS = (
    HealthTarget("recovery.missing_next_step_rate", 0.30),
    HealthTarget("recovery.mean_score", 0.85, higher_is_better=True),
    HealthTarget("promotions.pending_rate", 0.50),
    HealthTarget("wiki_judge.review_required_rate", 0.70),
    HealthTarget("jobs.dead_letter", 0),
    HealthTarget("hooks.codex.warning_count", 0),
    HealthTarget("hooks.claude.warning_count", 0),
)


def hook_summary(project_root: Path, adapter: str, event_log_path: str | None = None) -> dict[str, Any]:
    """Keep individual trace records out of the general-purpose health report."""
    report = summarize_hook_traces(project_root, adapter, event_log_path=event_log_path)
    report.pop("traces")
    report["diagnostics"] = dict(Counter(row["code"] for row in report["diagnostics"]))
    return report


def hook_summary_line(summary: dict[str, Any]) -> str:
    fields = ("state", "last_received_at", "last_enqueued_at", "last_success_at",
              "workspace_skip_count", "consecutive_workspace_skips",
              "pre_enqueue_failure_count", "unresolved_count", "warning_count")
    return f"{summary['adapter']} Stop " + " ".join(
        f"{key}={summary[key] if summary[key] is not None else '-'}" for key in fields
    )


def collect_health(project_root: Path | str) -> dict[str, Any]:
    paths = HarnessPaths(project_root=Path(project_root))
    data_dir = paths.data_dir
    report: dict[str, Any] = {
        "schema_version": HEALTH_SCHEMA_VERSION,
        "project_root": str(paths.project_root),
        "recovery": _recovery_metrics(paths.exports_dir / "recovery"),
        "summaries": _summary_metrics(paths.exports_dir / "summaries"),
        "atoms": _atom_metrics(data_dir / "atoms"),
        "promotions": _promotion_metrics(data_dir / "promotions"),
        "wiki_patches": _status_counts(data_dir / "wiki_patches"),
        "wiki_judge": _judge_metrics(data_dir / "wiki_decisions"),
        "jobs": _job_metrics(paths.index_dir),
        "hooks": {name: hook_summary(paths.project_root, name) for name in JOB_DATABASES},
        "storage": _storage_metrics(paths.exports_dir),
    }
    report["targets"] = [
        {
            "metric": target.metric,
            "limit": target.limit,
            "direction": ">=" if target.higher_is_better else "<=",
            "value": (value := _lookup(report, target.metric)),
            "status": target.evaluate(value),
        }
        for target in DEFAULT_TARGETS
    ]
    return report


def render_health_markdown(report: dict[str, Any]) -> str:
    recovery = report["recovery"]
    promotions = report["promotions"]
    judge = report["wiki_judge"]
    jobs = report["jobs"]
    storage = report["storage"]
    lines = [
        "# ACS health",
        "",
        f"- project_root: `{report['project_root']}`",
        "",
        "## Targets",
        "",
        "| Metric | Value | Target | Status |",
        "| --- | --- | --- | --- |",
    ]
    for target in report["targets"]:
        lines.append(
            f"| {target['metric']} | {_fmt(target['value'])} | {target['direction']} {_fmt(target['limit'])} | {target['status']} |"
        )
    lines += [
        "",
        "## Recovery briefs",
        "",
        f"- briefs: {recovery['count']} (mean score {_fmt(recovery['mean_score'])}, "
        f"missing next step {_fmt(recovery['missing_next_step_rate'])})",
        f"- summary source: {_fmt_counts(recovery['summary_source'])}",
        f"- issues: {_fmt_counts(recovery['issues'])}",
        "",
        "## Summaries",
        "",
        f"- unit summaries by mode: {_fmt_counts(report['summaries']['unit_modes'])}",
        "",
        "## Review backlog",
        "",
        f"- promotion candidates: {promotions['count']} ({_fmt_counts(promotions['statuses'])}); "
        f"pending rate {_fmt(promotions['pending_rate'])}",
        f"- wiki patches: {_fmt_counts(report['wiki_patches'])}",
        f"- write-judge decisions: {judge['count']} ({_fmt_counts(judge['decisions'])}); "
        f"mean score {_fmt(judge['mean_score'])}",
        f"- top judge issues: {_fmt_counts(judge['top_issues'])}",
        "",
        "## Stop hooks",
        "",
        *(f"- {hook_summary_line(summary)}" for summary in report["hooks"].values()),
        "",
        "## Jobs and storage",
        "",
    ]
    for name, statuses in jobs["by_queue"].items():
        lines.append(f"- {name} jobs: {_fmt_counts(statuses)}")
    lines += [
        f"- atoms: {_fmt_counts(report['atoms'])}",
        f"- exports: {_fmt_bytes(storage['exports_bytes'])} across {storage['exports_files']} files",
        f"- leftover tmp-* export dirs: {', '.join(storage['tmp_dirs']) or '-'}",
        "",
    ]
    return "\n".join(lines)


def _recovery_metrics(recovery_dir: Path) -> dict[str, Any]:
    scores: list[float] = []
    issues: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    count = 0
    missing_next = 0
    for payload in _iter_json(recovery_dir, "*.json"):
        if not isinstance(payload, dict):
            continue
        count += 1
        sources[str(payload.get("summary_source") or "packet")] += 1
        gate = payload.get("quality_gate") or {}
        if isinstance(gate.get("score"), (int, float)):
            scores.append(float(gate["score"]))
        codes = {str(issue.get("code")) for issue in gate.get("issues") or [] if isinstance(issue, dict)}
        issues.update(codes)
        if "missing_next_step" in codes:
            missing_next += 1
    return {
        "count": count,
        "mean_score": _mean(scores),
        "missing_next_step_rate": _rate(missing_next, count),
        "issues": dict(issues.most_common()),
        "summary_source": dict(sources.most_common()),
    }


def _summary_metrics(summary_dir: Path) -> dict[str, Any]:
    modes: Counter[str] = Counter()
    for payload in _iter_json(summary_dir, "*-unit-v2.json"):
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        modes[str((metadata or {}).get("mode") or "unknown")] += 1
    return {"unit_modes": dict(modes.most_common())}


def _atom_metrics(atoms_dir: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not atoms_dir.is_dir():
        return counts
    for path in sorted(atoms_dir.glob("*.jsonl")):
        try:
            with path.open(encoding="utf-8") as handle:
                counts[path.stem] = sum(1 for line in handle if line.strip())
        except OSError:
            continue
    return counts


def _promotion_metrics(promotions_dir: Path) -> dict[str, Any]:
    statuses: Counter[str] = Counter()
    for payload in _iter_json(promotions_dir, "*.json"):
        candidates = payload if isinstance(payload, list) else (payload or {}).get("candidates", [])
        for candidate in candidates or []:
            if isinstance(candidate, dict):
                statuses[str(candidate.get("status") or "unknown")] += 1
    count = sum(statuses.values())
    return {
        "count": count,
        "statuses": dict(statuses.most_common()),
        "pending_rate": _rate(statuses.get("pending", 0), count),
    }


def _status_counts(directory: Path) -> dict[str, int]:
    statuses: Counter[str] = Counter()
    for payload in _iter_json(directory, "*.json"):
        if isinstance(payload, dict):
            statuses[str(payload.get("status") or "unknown")] += 1
    return dict(statuses.most_common())


def _judge_metrics(decisions_dir: Path) -> dict[str, Any]:
    decisions: Counter[str] = Counter()
    issues: Counter[str] = Counter()
    scores: list[float] = []
    for payload in _iter_json(decisions_dir, "*.json"):
        if not isinstance(payload, dict):
            continue
        decisions[str(payload.get("decision") or "unknown")] += 1
        if isinstance(payload.get("score"), (int, float)):
            scores.append(float(payload["score"]))
        for issue in payload.get("issues") or []:
            code = issue.get("code") if isinstance(issue, dict) else issue
            if code:
                # Judges report the same code in different cases; count them together.
                issues[str(code).lower()] += 1
    count = sum(decisions.values())
    return {
        "count": count,
        "decisions": dict(decisions.most_common()),
        "review_required_rate": _rate(decisions.get("review_required", 0), count),
        "mean_score": _mean(scores),
        "top_issues": dict(issues.most_common(8)),
    }


def read_job_counts(path: Path) -> dict[str, int]:
    """Inspect existing queues without running migrations or creating database files."""
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT status, COUNT(*) FROM codex_jobs GROUP BY status").fetchall()
    finally:
        connection.close()
    return {str(status): int(total) for status, total in sorted(rows, key=lambda row: -row[1])}


def _job_metrics(index_dir: Path) -> dict[str, Any]:
    by_queue: dict[str, dict[str, int]] = {}
    for name, filename in JOB_DATABASES.items():
        path = index_dir / filename
        if not path.is_file():
            continue
        try:
            by_queue[name] = read_job_counts(path)
        except sqlite3.Error:
            by_queue[name] = {"unreadable": 1}
            continue
    return {
        "by_queue": by_queue,
        "dead_letter": sum(statuses.get("dead_letter", 0) for statuses in by_queue.values()),
    }


def _storage_metrics(exports_dir: Path) -> dict[str, Any]:
    total = 0
    files = 0
    if exports_dir.is_dir():
        for path in exports_dir.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
                    files += 1
            except OSError:
                continue
    tmp_dirs = sorted(path.name for path in exports_dir.glob("tmp-*") if path.is_dir()) if exports_dir.is_dir() else []
    return {"exports_bytes": total, "exports_files": files, "tmp_dirs": tmp_dirs}


def _iter_json(directory: Path, pattern: str) -> Iterator[Any]:
    if not directory.is_dir():
        return
    for path in sorted(directory.glob(pattern)):
        try:
            yield json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue


def _lookup(report: dict[str, Any], dotted: str) -> float | None:
    value: Any = report
    for part in dotted.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return float(value) if isinstance(value, (int, float)) else None


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.3f}".rstrip("0")
    return str(int(value)) if isinstance(value, float) else str(value)


def _fmt_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{key} {value}" for key, value in counts.items()) or "-"


def _fmt_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"
