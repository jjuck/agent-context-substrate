from __future__ import annotations

import json
from pathlib import Path

from agent_context_substrate.cli import main
from agent_context_substrate.context_budget import estimate, fit_hits
from agent_context_substrate.query_expansion import exact_match
from agent_context_substrate.retrieval_types import RetrievalHit
from agent_context_substrate.session_start import build_session_start_output
from agent_context_substrate.token_telemetry import TokenAttempt, read_usage_report, record_quality_result


def test_standard_deep_keep_valid_references_and_clip_multilingual_text():
    hit = RetrievalHit("id", "wiki", "x.md", "exact_name", '한글 \\"' * 5000, 1, ["wiki:x.md"])
    assert exact_match("exact_name", [hit])
    assert not exact_match("exact", [hit])
    for profile, cap in [("standard", 1500), ("deep", 4000)]:
        result = fit_hits([hit] * 6, profile)
        assert result and all(h.provenance == hit.provenance for h in result)
        assert estimate(json.dumps([h.to_dict() for h in result], ensure_ascii=False, indent=2)) <= cap


def test_exact_title_never_contacts_expander(tmp_path, monkeypatch, capsys):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "item.md").write_text("# RetryWindowExpired\n\nA retry policy.", encoding="utf-8")

    def forbidden(*a, **kw):
        raise AssertionError("unexpected LLM rewrite")

    monkeypatch.setattr("agent_context_substrate.query_expansion.expander_from_args", forbidden)
    assert (
        main(
            [
                "search-knowledge",
                "--project-root",
                str(tmp_path),
                "--wiki-root",
                str(wiki),
                "--query",
                "RetryWindowExpired",
                "--expand",
                "auto",
                "--context-profile",
                "standard",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)[0]["source_type"] == "wiki"


def test_session_start_counts_hint_in_context_budget(tmp_path, monkeypatch):
    from agent_context_substrate.session_start import FoundRecoveryBrief

    monkeypatch.setattr(
        "agent_context_substrate.session_start.find_recent_recovery_brief",
        lambda *a, **kw: FoundRecoveryBrief("s", "cwd", "2026-01-01", {"next_actions": ["가" * 300] * 6}, Path("x")),
    )
    result, _ = build_session_start_output(
        payload={"source": "startup", "cwd": "cwd"},
        config={"project_root": str(tmp_path)},
        env={"ACS_CONTEXT_PROFILE": "standard"},
    )
    text = result["hookSpecificOutput"]["additionalContext"]
    assert estimate(text) <= 600 and len(text) <= 4000 and "Next actions" in text


def test_rates_only_when_metered_and_same_quality(tmp_path, monkeypatch):
    paths = [tmp_path / "base", tmp_path / "current"]
    for path, values in zip(paths, [(200, 40, 5), (160, 40, 80)]):
        monkeypatch.setenv("ACS_TOKEN_TELEMETRY_PATH", str(path))
        monkeypatch.setenv("ACS_TELEMETRY_TASK_ID", "same")
        with TokenAttempt(provider="demo", model="small", prompt="p", label="wiki evidence") as attempt:
            attempt.usage(dict(zip(["input", "cached", "output"], values)))
        record_quality_result(task_id="same", passed=True, quality_version="v1")
    rates = {"currency": "units", "models": {"demo/small": {"input": 2, "cached": 1, "output": 5}}}
    comparison = read_usage_report(paths[1], baseline_path=paths[0], rates=rates)["comparison"]
    assert comparison["meets_25_percent_input_reduction"] and comparison["total_cost_nonincrease"] is False
    assert comparison["baseline_cost"]["total"] == 385 / 1_000_000
    with paths[1].open("a", encoding="utf-8") as stream:
        stream.write("bad record\n")
    assert (
        read_usage_report(paths[1], baseline_path=paths[0], rates=rates)["comparison"]["uncached_input_reduction"]
        is None
    )
