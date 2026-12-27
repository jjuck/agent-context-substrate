import json
from pathlib import Path

import pytest

from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.search_index import rebuild_search_index


@pytest.fixture(params=("lexical", "hybrid"))
def search(tmp_path, request):
    wiki = tmp_path / "wiki"
    project = tmp_path / "project"
    backend = request.param

    def run(query):
        if backend == "hybrid":
            rebuild_search_index(project, wiki)
        return search_knowledge(query, project_root=project, wiki_root=wiki, backend=backend)

    return run, project, wiki


def _write_page(wiki: Path, path: str, content: str):
    page = wiki / "20 지식" / path
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(content, encoding="utf-8")
    return page


def test_returns_full_document_date_evidence_and_rejects_unconfirmed_or_unrelated_dates(search):
    run, _, wiki = search
    query = "What is the approved production rollout date for Cedar?"
    _write_page(wiki, "north.md", "# North\nNorth production rollout was approved for 2025-08-15.")
    _write_page(wiki, "stage.md", "# Cedar staging\nCedar staging rollout was approved for 2025-07-15.")
    _write_page(wiki, "trial.md", "# Cedar draft\nThe tentative Cedar production rollout date is 2025-08-10.")
    assert run(query) == []

    _write_page(
        wiki, "cedar.md",
        "# Cedar production\n" + "Status checklist. " * 70 + "\nCedar production rollout was approved for Aug. 21.",
    )
    hits = run(query)
    assert [hit.source_path for hit in hits] == ["20 지식/cedar.md"]
    assert "Aug. 21" in hits[0].snippet
    assert hits[0].search_text is None


def test_date_value_with_korean_suffix_and_format_question(search):
    run, _, wiki = search
    _write_page(wiki, "policy.md", "# Import\nThe import date format uses ISO timestamps.")
    assert run("What date format does the import use?")[0].title == "Import"
    assert run("Cedar 배포 날짜를 알려줘") == []
    _write_page(wiki, "release.md", "# Cedar\nCedar 배포 일정을 2026-03-10으로 확정했다.")
    hits = run("Cedar의 확정된 배포 날짜는 언제인가요?")
    assert len(hits) == 1 and "2026-03-10으로" in hits[0].snippet


def test_disclaimed_examples_require_explicit_intent_and_do_not_hide_real_decisions(search):
    run, _, wiki = search
    _write_page(wiki, "demo.md", "# Meridian\nMeridian 시험용 값은 81초이며 운영에 적용하지 않는다.")
    assert run("Meridian 시간 제한") == []
    assert "81초" in run("Meridian 시험용 값")[0].snippet
    assert run("시험용 값 말고 Meridian 운영 시간 제한") == []
    _write_page(
        wiki, "decision.md",
        "# Meridian\nMeridian timeout for mock data is 45s, not for production. "
        "Meridian timeout confirmed at 12s.\nNext action: check the service timer.",
    )
    hits = run("Meridian timeout")
    assert len(hits) == 1
    assert "12s" in hits[0].snippet and "45s" not in hits[0].snippet
    assert "45s" in run("Meridian mock timeout")[0].snippet
    assert "Next action" in run("service timer")[0].snippet


def test_wrapped_disclaimer_does_not_erase_independent_history(search):
    run, _, wiki = search
    _write_page(wiki, "policy.md", "# River\nTrial configuration.\nRiver timeout: 30s.\nNot for production.")
    assert run("River timeout") == []
    _write_page(wiki, "rollout.md", "# River\nRiver trial timeout: 30s.\nNot for production.\nRiver uses 20s.")
    hit = run("River")[0]
    assert "20s" in hit.snippet and "30s" not in hit.snippet


def test_same_topic_trial_does_not_leak_via_generated_title(search):
    run, project, _ = search
    claims = project / "data/atoms/claims.jsonl"
    claims.parent.mkdir(parents=True)
    record = {"atom_id": "setting", "text": "Unapproved trial: North limit 17. North limit confirmed at 8."}
    claims.write_text(json.dumps(record) + "\n", encoding="utf-8")
    hit = run("North limit")[0]
    assert "17" not in hit.title + hit.snippet
    assert "8" in hit.snippet and hit.provenance[0] == "claim:setting"
    assert "17" in run("North trial limit")[0].snippet


def test_real_testing_work_remains_searchable(search):
    run, _, wiki = search
    _write_page(wiki, "run.md", "# Atlas\nAtlas sandbox integration completed. Next step: test data migration.")
    assert "completed" in run("Atlas integration")[0].snippet


def test_korean_particles_and_technical_identifiers_preserve_exact_matches(search):
    run, project, _ = search
    claims = project / "data/atoms/claims.jsonl"
    claims.parent.mkdir(parents=True)
    records = {
        "fixture": "The CacheLeaseLostTest error is raised only during the smoke test.",
        "incident": "The CacheLeaseLost error identifies an expired lease. Use LEASE_RULES.",
        "ui": "검색기능을 배포했다.",
    }
    claims.write_text(
        "".join(json.dumps({"atom_id": key, "text": text}) + "\n" for key, text in records.items()),
        encoding="utf-8",
    )
    for query in ("CacheLeaseLost가 발생한 오류", "LEASE_RULES"):
        hits = run(query)
        assert [hit.provenance[0] for hit in hits] == ["claim:incident"]
    hits = run("검색 배포")
    assert hits[0].provenance[0] == "claim:ui"
