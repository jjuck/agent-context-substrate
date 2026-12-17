from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

from ..retrieval_eval import compare_to_baseline, quality_metrics, run_retrieval_eval

# Metrics where a smaller number is better; everything else should not go down.
LOWER_IS_BETTER = ("forbidden_rate",)


def register_retrieval_eval_command(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "eval-retrieval",
        help="Measure search-knowledge quality and latency on a fixed corpus",
        description=(
            "Run the queries in <corpus>/queries.jsonl against a temporary copy of <corpus>/project and "
            "<corpus>/wiki. Reports Recall@k, full-evidence recall, MRR, abstention and p50/p95 latency."
        ),
    )
    parser.add_argument("--corpus", required=True, help="Corpus directory (see retrieval_eval.py for the layout)")
    parser.add_argument(
        "--backend",
        choices=["lexical", "hybrid", "auto"],
        default=None,
        help="Search backend to evaluate (hybrid builds the FTS index in the temporary copy)",
    )
    parser.add_argument("--repeats", type=int, default=3, help="Runs per query; latency uses the median")
    parser.add_argument("--baseline", default=None, help="Baseline metrics JSON to compare against")
    parser.add_argument("--write-baseline", default=None, help="Write the quality metrics (no latency) to this file")
    parser.add_argument("--fail-on-regression", action="store_true", help="Exit 1 if any metric is worse than baseline")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON")


def handle_eval_retrieval_command(*, args: Any) -> int:
    report = run_retrieval_eval(Path(args.corpus), repeats=args.repeats, backend=args.backend)
    if args.write_baseline:
        Path(args.write_baseline).write_text(
            json.dumps(quality_metrics(report), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    comparison = _compare(report, Path(args.baseline)) if args.baseline else None
    if args.json:
        if comparison is not None:
            report = {**report, "baseline_comparison": comparison}
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for key, value in quality_metrics(report).items():
            if "/" not in key:
                print(f"{key}={value}")
        print(f"latency_ms_p50={report['latency_ms']['p50']} latency_ms_p95={report['latency_ms']['p95']}")
        print(f"misses={','.join(report['misses']) or '-'}")
        if comparison is not None:
            for key, change in comparison["deltas"].items():
                print(f"delta {key}: {change['baseline']} -> {change['current']}")
            print(f"regressions={','.join(comparison['regressions']) or '-'}")
    if comparison is None:
        return 0
    return 1 if comparison["regressions"] and args.fail_on_regression else 0


def _compare(report: dict[str, Any], baseline_path: Path) -> dict[str, Any]:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    regressions: list[str] = []
    deltas: dict[str, dict[str, float]] = {}
    for key, before, after in compare_to_baseline(report, baseline):
        if before is None or math.isnan(after):
            continue
        worse = after > before if any(token in key for token in LOWER_IS_BETTER) else after < before
        if worse:
            regressions.append(key)
        if before != after:
            deltas[key] = {"baseline": before, "current": after}
    return {"baseline": str(baseline_path), "regressions": regressions, "deltas": deltas}
