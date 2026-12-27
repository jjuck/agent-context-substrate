from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def runner(tmp_path):
    main = runpy.run_path(str(ROOT / "scripts" / "verify_quality.py"))["main"]
    wheel = tmp_path / "private-build.whl"
    wheel.write_bytes(b"mock wheel bytes")
    digest = sha256(wheel.read_bytes()).hexdigest()
    output = tmp_path / "reports"
    args = ["--wheel", str(wheel), "--expect-wheel-sha256", digest, "--output", str(output)]
    return main, args, output


def _perfect_route(questions, summarize):
    rows = []
    for query in questions:
        count = len(query.get("requires", []))
        ack = bool(query.get("acknowledges"))
        match = {"first_rank": 1 if count else None, "required_at_1": count, "required_at_5": count,
                 "acknowledgement_rank": 1 if ack else None, "conflict_rank": None}
        rows.append({
            "id": query["id"], "required_count": count, "has_acknowledgement": ack,
            "has_conflict_label": bool(query.get("conflicts")), "hit_count": int(bool(count or ack)),
            "hits_without_turn_attribution": 0, "selected": match, "preview": match,
        })
    return {
        "questions": rows, "differing_repeat_query_ids": [],
        **{surface: {"overall": summarize(rows, surface)} for surface in ("selected", "preview")},
    }


def _perfect_case(row):
    return {
        "id": row["id"], "language": row["language"], "expected_state": row["state"], "state": row["state"],
        "decision_findings": [{"result": "recovered"} for _ in row.get("decisions", [])],
        "action_findings": [{"result": "recovered"} for _ in row.get("actions", [])],
        "missed_next": False, "false_completion": False, "completed_with_actions": False,
        "unsupported_completion_evidence": False, "recovery_output_valid": True, "stale_decisions": [],
        "stale_actions": [], "state_recovered_with_evidence": True, "unlabeled_actions": [],
    }


def test_verify_quality_rejects_wrong_wheel_hash(runner, capsys):
    main, args, output = runner
    args[3] = "0" * 64
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
    assert "wheel SHA-256 mismatch" in capsys.readouterr().err
    assert not output.exists()


def test_verify_quality_does_not_overwrite_previous_results(runner, capsys):
    main, args, output = runner
    output.mkdir()
    existing = output / "summary.json"
    existing.write_text("previous report", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
    assert "--output must be a new directory" in capsys.readouterr().err
    assert existing.read_text(encoding="utf-8") == "previous report"


@pytest.mark.parametrize("partial_failure", [False, True])
@pytest.mark.parametrize("opaque", [False, True])
def test_verify_quality_runs_every_frozen_evaluator_and_checks_reports(
    runner, monkeypatch, capsys, partial_failure, opaque,
):
    main, args, output = runner
    mode = "opaque-uuid5-v1" if opaque else "fixture"
    if opaque:
        args.append("--opaque-session-ids")
    calls = set()
    monkeypatch.setenv("ACS_TOKEN_TELEMETRY_PATH", "private-telemetry.jsonl")

    def fake_run(command, **kwargs):
        assert command[:3] == [sys.executable, "-I", "-B"]
        assert kwargs["cwd"] == output
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        assert "ACS_TOKEN_TELEMETRY_PATH" not in kwargs["env"]
        assert "--require-thresholds" in command

        def flag(name):
            return command[command.index(name) + 1]

        fixture = Path(flag("--fixture"))
        report = Path(flag("--output"))
        suite = fixture.parent.name
        case = fixture.stem
        calls.add((suite, case))
        assert Path(command[3]) == ROOT / "scripts" / f"evaluate_{suite}.py"
        assert flag("--expect-sha256") == sha256(fixture.read_bytes()).hexdigest()
        assert flag("--wheel") == args[1]
        assert flag("--expect-wheel-sha256") == args[3]
        assert ("--details" in command) == ("--repeats" in command) == (suite == "independent_recall")
        if suite == "independent_recall":
            assert flag("--repeats") == "3"

        if partial_failure and (suite, case) == ("episode_quality", "development"):
            return subprocess.CompletedProcess(command, 0)
        details = {"fixture_sha256": flag("--expect-sha256"), "wheel_sha256": args[3], "implementation": args[1]}
        details["summary_mode"] = "heuristic"
        data = json.loads(fixture.read_bytes())
        assert ("--opaque-session-ids" in command) == (opaque and suite == "independent_recall")
        if suite == "independent_recall":
            details["session_id_mode"] = mode
            summarize = runpy.run_path(command[3])["summarize"]
            details.update(limit=5, questions=len(data["questions"]), repeats=3, failed_or_unmeasured_checks={}, routes={
                key: _perfect_route(data["questions"], summarize)
                for key in ("knowledge-lexical", "knowledge-hybrid", "conversation")
            })
            if partial_failure and case == "engineering":
                if opaque:
                    details["session_id_mode"] = "fixture"
                else:
                    details["routes"]["conversation"]["questions"].pop()
            if partial_failure and case == "operations":
                # A successful process cannot override a discrepancy between rows and rates.
                details["routes"]["conversation"]["preview"]["overall"]["recall_at_5"]["numerator"] = 0
        else:
            cases = [_perfect_case(row) for row in data["cases"]]
            aggregate = runpy.run_path(command[3])["aggregate"]
            if partial_failure and case == "software":
                # The computed rate still looks perfect if a hard decision disappears from the denominator.
                next(row for row in cases if row["decision_findings"])["decision_findings"].pop()
            details.update(cases=cases, metrics=aggregate(cases, expected_case_ids={row["id"] for row in cases}))
        if partial_failure and (suite, case) == ("independent_recall", "fresh"):
            details["wheel_sha256"] = "0" * 64
        report.write_text(json.dumps(details), encoding="utf-8")
        failed = partial_failure and (suite, case) == ("independent_recall", "admission")
        return subprocess.CompletedProcess(command, int(failed))

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert main(args) == int(partial_failure)
    assert calls == {
        *(("independent_recall", name) for name in (
            "corpus", "admission", "software", "korean", "fresh", "field", "engineering", "operations", "continuity",
        )),
        *(("episode_quality", name) for name in ("development", "admission", "software")),
    }
    emitted = capsys.readouterr().out
    assert emitted == (output / "summary.json").read_text(encoding="utf-8")
    assert "private-build.whl" not in emitted
    summary = json.loads(emitted)
    assert summary["scope"] == "synthetic_regression_only"
    assert summary["recall_session_id_mode"] == mode
    if partial_failure:
        assert summary["passed"] == 6
        assert summary["synthetic_totals"] is None
        assert summary["failed"] == ["independent_recall/admission", "independent_recall/fresh",
                                     "independent_recall/engineering", "independent_recall/operations",
                                     "episode_quality/development", "episode_quality/software"]
        results = {item["id"]: item for item in summary["results"]}
        assert results["independent_recall/admission"]["status"] == "evaluator_failed"
        assert results["independent_recall/admission"]["exit_code"] == 1
        assert (output / results["independent_recall/admission"]["report"]).is_file()
        assert results["independent_recall/fresh"]["status"] == "invalid_or_missing_report"
        assert results["independent_recall/engineering"]["status"] == "incomplete_or_failed_checks"
        assert results["independent_recall/operations"]["status"] == "incomplete_or_failed_checks"
        assert results["episode_quality/software"]["status"] == "incomplete_or_failed_checks"
        assert results["episode_quality/development"]["report"] is None
    else:
        assert summary["passed"] == 12
        assert summary["failed"] == []
        totals = summary["synthetic_totals"]
        for route in totals["routes"].values():
            for surface in ("preview", "selected"):
                assert route[surface]["recall_at_5"]["denominator"] == 225
                assert route[surface]["labelled_conflict_at_5"]["denominator"] == 39
                assert route[surface]["unavailable_nonempty_without_acknowledgement"]["denominator"] == 45
        assert totals["recovery"]["decision_recovery"] == {"count": 63, "total": 63, "rate": 1.0}
        assert totals["recovery"]["incomplete_session_next_miss"]["total"] == 36
        assert sorted(path.name for path in output.glob("*.json")) == sorted(
            ["summary.json", *(item["report"] for item in summary["results"])]
        )


def test_verify_quality_rejects_changed_or_missing_fixture_before_launch(runner, monkeypatch, tmp_path):
    main, args, output = runner
    data = tmp_path / "tests" / "fixtures" / "episode_quality"
    data.mkdir(parents=True)
    (data / "development.json").write_text("changed bytes", encoding="utf-8")
    monkeypatch.setitem(main.__globals__, "ROOT", tmp_path)
    monkeypatch.setitem(main.__globals__, "FIXTURES", {
        "episode_quality": main.__globals__["FIXTURES"]["episode_quality"],
    })

    def unexpected_launch(*args, **kwargs):
        pytest.fail("an evaluator was launched for a changed or missing fixture")

    monkeypatch.setattr(subprocess, "run", unexpected_launch)
    assert main(args) == 1
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    assert summary["passed"] == 0
    assert [row["status"] for row in summary["results"]] == [
        "fixture_hash_mismatch", "fixture_unreadable", "fixture_unreadable",
    ]
