"""Run the frozen synthetic ACS quality regressions against one local wheel."""

from __future__ import annotations

import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
from runpy import run_path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = {
    "independent_recall": {
        "corpus": "5c8c452296c5365c715a0a3947b113234a89ec33813315cf8b508dd5ea570294",
        "admission": "eaccaae439cc2ba9ef89a95da352957a84ad320630e9bf3f7ac2296d0b41fa53",
        "software": "3fe699e2c49cfdb41e9a0068887798b924ffe60ddb2cfeca3cd3a9593bddb96d",
        "korean": "d7339ef7b70861eecf6c8d4c3d0583b8dcb0ee487a8904507880a3d3cb7887b5",
        "fresh": "df4bb2d440a7068d1b7a256289e1984b88cf4980f5412a00fa6dcae821cb4f6d",
        "field": "cd77a09c43a7842d758551fb4878a9b19033bd1388898c99023d0d5a09de8295",
        "engineering": "fd01a1f45fa2bb277121967a8871a456c1d8253c1fbfaf80ddc295dfd43d60b3",
        "operations": "0c99a96085b57d50f2957dc45979c5784ad3cf935826960b65cbaf66dabc8df8",
        "continuity": "242ca1bb2f5950e3576de2d65637533a3c01e6cff9d8077f31dfccd69934fe52",
    },
    "episode_quality": {
        "development": "fff0ee86d9a949dc2504152c1b64fb962e7bd8f90b9e72cca0902f1791a6d62c",
        "admission": "41d4beec66ebf4006e0c77f3a49345e77ae18d39183669f120a8fc605090bd7c",
        "software": "4475b2369063472cc1f4a6cfc7053b368e09b966897d555dbba4c36c26470b42",
    },
}


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _accepted(suite: str, report: dict, fixture: Path, repeats: int, session_id_mode: str, scorer: dict) -> bool:
    """Verify that a successful process scored the complete requested set."""
    source = json.loads(fixture.read_bytes())
    if report.get("summary_mode") != "heuristic":
        return False
    if suite == "episode_quality":
        metrics = report["metrics"]
        cases = {case["id"]: case for case in source["cases"]}
        return (
            metrics["synthetic_thresholds_met"] is True and metrics["case_results_complete"] is True
            and metrics["cases"] == len(cases) == len(source["cases"]) == len(report["cases"])
            and metrics == scorer["aggregate"](report["cases"], expected_case_ids=set(cases))
            and all(
                row["expected_state"] == cases[row["id"]]["state"]
                and row["language"] == cases[row["id"]]["language"] and row["state"] in scorer["STATES"]
                and len(row["decision_findings"]) == len(cases[row["id"]].get("decisions", []))
                and len(row["action_findings"]) == len(cases[row["id"]].get("actions", []))
                for row in report["cases"]
            )
        )
    routes = report["routes"]
    questions = source["questions"]
    return (
        report["session_id_mode"] == session_id_mode
        and report["failed_or_unmeasured_checks"] == {} and report["repeats"] == repeats
        and report["limit"] == 5 and report["questions"] == len(questions)
        and set(routes) == {"knowledge-lexical", "knowledge-hybrid", "conversation"}
        and all(
            route["differing_repeat_query_ids"] == [] and len(route["questions"]) == len(questions) and all(
                row["id"] == q["id"] and row["required_count"] == len(q.get("requires", []))
                and row["has_conflict_label"] is bool(q.get("conflicts"))
                and row["has_acknowledgement"] is bool(q.get("acknowledges"))
                for row, q in zip(route["questions"], questions, strict=True)
            )
            and all(
                route[surface]["overall"] == scorer["summarize"](route["questions"], surface)
                for surface in ("selected", "preview")
            )
            for route in routes.values()
        )
        and not scorer["check_evidence"](routes, repeats=repeats)
    )


def _totals(verified: dict[str, list[dict]], scorers: dict[str, dict]) -> dict:
    """Pool the rows once, without averaging rounded rates or counting timing repeats."""
    recall = scorers["independent_recall"]
    routes = {}
    for name in recall["ROUTES"]:
        questions = [row for r in verified["independent_recall"] for row in r["routes"][name]["questions"]]
        routes[name] = {s: recall["summarize"](questions, s) for s in ("selected", "preview")}
    # IDs need only be unique within one independently authored fixture.
    cases = [
        {**row, "id": (group, row["id"])}
        for group, report in enumerate(verified["episode_quality"]) for row in report["cases"]
    ]
    recovery = scorers["episode_quality"]["aggregate"](cases, expected_case_ids={row["id"] for row in cases})
    return {"routes": routes, "recovery": recovery}


def _evaluate(
    suite: str, name: str, digest: str, args: argparse.Namespace, env: dict[str, str],
    scorers: dict[str, dict], verified: dict[str, list[dict]],
) -> dict:
    fixture = ROOT / "tests" / "fixtures" / suite / f"{name}.json"
    report = args.output / f"{suite}-{name}.json"
    result = {"id": f"{suite}/{name}", "fixture_sha256": digest, "report": None, "exit_code": None}
    try:
        fixture_hash = _sha256(fixture)
    except OSError:
        return {**result, "status": "fixture_unreadable"}
    if fixture_hash != digest:
        return {**result, "status": "fixture_hash_mismatch"}

    evaluator = ROOT / "scripts" / f"evaluate_{suite}.py"
    command = [
        sys.executable, "-I", "-B", str(evaluator),
        "--fixture", str(fixture), "--expect-sha256", digest,
        "--wheel", str(args.wheel), "--expect-wheel-sha256", args.expect_wheel_sha256,
        "--output", str(report), "--require-thresholds",
    ]
    if suite == "independent_recall":
        command.extend(["--details", "--repeats", str(args.repeats)])
        if args.opaque_session_ids:
            command.append("--opaque-session-ids")
    try:
        result["evaluator_sha256"] = _sha256(evaluator)
        completed = subprocess.run(
            command, cwd=args.output, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        return {**result, "status": "evaluator_launch_failed"}
    result["exit_code"] = completed.returncode
    if report.is_file():
        result["report"] = report.name
        result["report_sha256"] = _sha256(report)
    if completed.returncode:
        return {**result, "status": "evaluator_failed"}
    try:
        details = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {**result, "status": "invalid_or_missing_report"}
    if not isinstance(details, dict) or (
        details.get("fixture_sha256") != digest or details.get("wheel_sha256") != args.expect_wheel_sha256
    ):
        return {**result, "status": "invalid_or_missing_report"}
    try:
        # Reuse pure scoring functions from our repository even under python -I.
        # The wheel and synthetic stores stay in the isolated child process.
        if suite not in scorers:
            scorers[suite] = run_path(str(evaluator))
        if not _accepted(suite, details, fixture, args.repeats, args.session_id_mode, scorers[suite]):
            return {**result, "status": "incomplete_or_failed_checks"}
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError):
        return {**result, "status": "invalid_or_missing_report"}
    verified[suite].append(details)
    return {**result, "status": "passed"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--expect-wheel-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True, help="Create a new report directory")
    parser.add_argument("--repeats", type=int, default=3, help="Search repeats for timing and determinism (minimum 2)")
    parser.add_argument("--opaque-session-ids", action="store_true",
                        help="Run all retrieval suites with stable opaque session IDs instead of descriptive names")
    args = parser.parse_args(argv)
    args.session_id_mode = "opaque-uuid5-v1" if args.opaque_session_ids else "fixture"
    args.expect_wheel_sha256 = args.expect_wheel_sha256.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", args.expect_wheel_sha256):
        parser.error("--expect-wheel-sha256 must be a 64-character hexadecimal SHA-256")
    if args.repeats < 2:
        parser.error("--repeats must be at least 2")
    try:
        args.wheel = args.wheel.resolve(strict=True)
        if args.wheel.suffix != ".whl" or not args.wheel.is_file():
            parser.error("--wheel must refer to a regular .whl file")
        if _sha256(args.wheel) != args.expect_wheel_sha256:
            parser.error("wheel SHA-256 mismatch")
    except OSError:
        parser.error("wheel could not be read")
    try:
        args.output = args.output.resolve()
        args.output.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error("--output must be a new directory")
    except OSError:
        parser.error("--output directory could not be created")

    # The evaluators construct their own temporary synthetic stores. Discard ACS
    # overrides such as telemetry destinations and enabled experimental routes.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("ACS_")}
    scorers: dict[str, dict] = {}
    verified: dict[str, list[dict]] = {suite: [] for suite in FIXTURES}
    results = [
        _evaluate(suite, name, digest, args, env, scorers, verified)
        for suite, fixtures in FIXTURES.items()
        for name, digest in fixtures.items()
    ]
    failed = [item["id"] for item in results if item["status"] != "passed"]
    summary = {
        "scope": "synthetic_regression_only",
        "wheel_sha256": args.expect_wheel_sha256,
        "recall_repeats": args.repeats,
        "recall_session_id_mode": args.session_id_mode,
        "passed": len(results) - len(failed),
        "failed": failed,
        "synthetic_totals": None if failed else _totals(verified, scorers),
        "results": results,
    }
    rendered = json.dumps(summary, indent=2) + "\n"
    with (args.output / "summary.json").open("x", encoding="utf-8") as stream:
        stream.write(rendered)
    print(rendered, end="")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
