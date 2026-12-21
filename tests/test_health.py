import json
import sqlite3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_context_substrate.cli import main  # noqa: E402
from agent_context_substrate.health import collect_health, render_health_markdown  # noqa: E402


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _seed_project(root: Path) -> None:
    data = root / "data"
    _write(
        data / "exports" / "recovery" / "a.json",
        {"summary_source": "unit_summary_v2", "quality_gate": {"score": 1.0, "issues": []}},
    )
    _write(
        data / "exports" / "recovery" / "b.json",
        {"quality_gate": {"score": 0.6, "issues": [{"code": "missing_next_step"}, {"code": "missing_active_context"}]}},
    )
    (data / "exports" / "recovery" / "broken.json").write_text("{nope", encoding="utf-8")
    _write(data / "exports" / "summaries" / "a-unit-v2.json", {"metadata": {"mode": "claude-cli"}})
    _write(data / "exports" / "summaries" / "b-unit-v2.json", {"metadata": {"mode": "heuristic"}})
    (data / "exports" / "tmp-smoke-wiki").mkdir(parents=True)
    _write(data / "promotions" / "a.json", [{"status": "pending"}, {"status": "applied"}, {"status": "pending"}])
    _write(data / "promotions" / "b.json", [{"status": "pending"}])
    _write(data / "wiki_patches" / "a.json", {"status": "proposed"})
    _write(
        data / "wiki_decisions" / "a.json",
        {"decision": "review_required", "score": 0.4, "issues": [{"code": "WEAK_EVIDENCE"}]},
    )
    _write(
        data / "wiki_decisions" / "b.json",
        {"decision": "apply_flexible", "score": 0.9, "issues": [{"code": "weak_evidence"}]},
    )
    atoms = data / "atoms"
    atoms.mkdir(parents=True)
    (atoms / "claims.jsonl").write_text('{"id": 1}\n{"id": 2}\n\n', encoding="utf-8")
    index = data / "index"
    index.mkdir(parents=True)
    connection = sqlite3.connect(index / "claude_jobs.sqlite3")
    connection.execute("CREATE TABLE codex_jobs (id INTEGER PRIMARY KEY, status TEXT NOT NULL)")
    connection.executemany(
        "INSERT INTO codex_jobs (status) VALUES (?)", [("completed",), ("completed",), ("dead_letter",)]
    )
    connection.commit()
    connection.close()


def test_collect_health_reports_quality_backlog_and_targets(tmp_path) -> None:
    _seed_project(tmp_path)

    report = collect_health(tmp_path)

    assert report["recovery"]["count"] == 2
    assert report["recovery"]["mean_score"] == 0.8
    assert report["recovery"]["missing_next_step_rate"] == 0.5
    assert report["recovery"]["summary_source"] == {"unit_summary_v2": 1, "packet": 1}
    assert report["summaries"]["unit_modes"] == {"claude-cli": 1, "heuristic": 1}
    assert report["promotions"] == {"count": 4, "statuses": {"pending": 3, "applied": 1}, "pending_rate": 0.75}
    assert report["wiki_patches"] == {"proposed": 1}
    assert report["wiki_judge"]["review_required_rate"] == 0.5
    assert report["wiki_judge"]["top_issues"] == {"weak_evidence": 2}
    assert report["jobs"]["by_queue"] == {"claude": {"completed": 2, "dead_letter": 1}}
    assert report["jobs"]["dead_letter"] == 1
    assert report["atoms"] == {"claims": 2}
    assert report["storage"]["tmp_dirs"] == ["tmp-smoke-wiki"]
    statuses = {target["metric"]: target["status"] for target in report["targets"]}
    assert statuses == {
        "recovery.missing_next_step_rate": "warn",
        "recovery.mean_score": "warn",
        "promotions.pending_rate": "warn",
        "wiki_judge.review_required_rate": "ok",
        "jobs.dead_letter": "warn",
        "hooks.codex.warning_count": "ok",
        "hooks.claude.warning_count": "warn",
    }
    markdown = render_health_markdown(report)
    assert "| recovery.missing_next_step_rate | 0.5 | <= 0.3 | warn |" in markdown
    assert "claude jobs: completed 2, dead_letter 1" in markdown


def test_collect_health_on_empty_project_is_unknown_not_an_error(tmp_path) -> None:
    report = collect_health(tmp_path)

    assert report["recovery"]["count"] == 0
    assert report["jobs"] == {"by_queue": {}, "dead_letter": 0}
    statuses = {target["metric"]: target["status"] for target in report["targets"]}
    assert statuses["recovery.missing_next_step_rate"] == "unknown"
    assert statuses["jobs.dead_letter"] == "ok"
    assert "# ACS health" in render_health_markdown(report)


def test_health_cli_json_and_fail_on_warn(tmp_path, capsys) -> None:
    _seed_project(tmp_path)

    assert main(["health", "--project-root", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["promotions"]["count"] == 4

    assert main(["health", "--project-root", str(tmp_path), "--fail-on-warn"]) == 1
    assert "## Review backlog" in capsys.readouterr().out
