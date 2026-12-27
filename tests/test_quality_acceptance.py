from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.quality_review import (
    WIKI_FIELDS,
    prepare_review,
    prepare_wiki_comparison,
    score_review,
    score_wiki_comparison,
)


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _fill(directory: Path, kind: str, values: list[list]) -> None:
    path = directory / f"{kind}.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    for row, score in zip(rows[1:], values):
        row[1:-1] = score
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows(rows)


@pytest.fixture
def source(tmp_path):
    root, wiki = tmp_path / "project", tmp_path / "wiki"
    exports = root / "data" / "exports"
    summaries = exports / "summaries"
    index = root / "data" / "index"
    summaries.mkdir(parents=True)
    index.mkdir()
    wiki.mkdir()
    ledger = {}
    for i in range(31):
        session = f"session-{i}"
        raw = exports / f"{session}.json"
        _write_json(raw, {"id": session})
        _write_json(summaries / f"{session}-unit-v2.json", {"session_id": session, "state": "active"})
        ledger[session] = {"status": "completed", "session_id": session, "artifact_paths": {"raw_export_path": str(raw)}}
    _write_json(index / "session_ledger.json", {"session_finalize": ledger})
    for i in range(11):
        (wiki / f"topic-{i}.md").write_text(f"Topic {i}", encoding="utf-8")
    return root, wiki


def _summary_scores(count: int) -> list[list]:
    return [
        ["completed", 10, 9, 0, 0, 0, 0],
        ["active", 0, 0, 2, 1, 0, 0],
        *([["blocked", 0, 0, 1, 0, 0, 0]] * 4),
        *([["unknown", 0, 0, 0, 0, 0, 0]] * (count - 6)),
    ]


def test_review_acceptance_at_plan_boundaries(tmp_path, source):
    directory = tmp_path / "review"
    prepare_review(*source, directory, seed="sample")
    blank = score_review(directory)
    assert blank["summary"]["acceptance"]["status"] == "insufficient_evidence"
    assert blank["wiki"]["acceptance"]["status"] == "insufficient_evidence"
    _fill(directory, "summary", _summary_scores(30))
    _fill(directory, "wiki", [[20, 19, 4, 4, 4, 4, 4, 0, 0]] * 10)
    result = score_review(directory)
    summary, wiki = result["summary"], result["wiki"]
    assert result["review_provenance"]["status"] == "unverified"
    assert result["source_integrity"] == {"status": "unchecked"}
    assert summary["state_counts"] == {"active": 1, "blocked": 4, "completed": 1, "unknown": 24}
    assert summary["decision_recall"] == {"numerator": 9, "denominator": 10, "value": .9}
    assert summary["next_step_miss"] == {"numerator": 1, "denominator": 5, "value": .2}
    assert wiki["claim_support"]["value"] == .95
    assert summary["acceptance"]["status"] == wiki["acceptance"]["status"] == "passed"


def test_cli_scoring_verifies_all_sample_sources_without_claiming_human_review(tmp_path, source, capsys):
    root, wiki = source
    directory = tmp_path / "review"
    report = tmp_path / "retrieval.json"
    _write_json(report, {"queries": 1, "per_query": [{"id": "q-1", "split": "holdout", "category": "no_answer"}]})
    prepare_review(root, wiki, directory, seed="sample", retrieval_report=report)
    _fill(directory, "summary", _summary_scores(30))
    _fill(directory, "wiki", [[20, 19, 4, 4, 4, 4, 4, 0, 0]] * 10)
    _fill(directory, "answers", [[0]])
    args = ["quality-review", "score", "--directory", str(directory), "--project-root", str(root),
            "--wiki-root", str(wiki), "--retrieval-report", str(report)]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["source_integrity"] == {"status": "verified_unchanged", "scopes": ["summary", "wiki", "answers"]}
    assert result["review_provenance"]["status"] == "unverified"
    assert result["summary"]["acceptance"]["status"] == "passed"
    assert result["answers"]["acceptance"]["status"] == "insufficient_evidence"
    with pytest.raises(SystemExit, match="source revalidation requires --retrieval-report"):
        main(args[:-2])


@pytest.mark.parametrize("kind,field", [("summary", "artifact"), ("summary", "raw"), ("wiki", "artifact")])
def test_revalidation_rejects_modified_artifact_bytes(tmp_path, source, kind, field):
    root, wiki = source
    directory = tmp_path / "review"
    prepare_review(root, wiki, directory, seed="sample", sessions=1, topics=1)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    path = (root if kind == "summary" else wiki) / manifest["samples"][kind][0][field]
    path.write_text("changed", encoding="utf-8")
    expected = "raw export" if field == "raw" else kind
    with pytest.raises(ValueError, match=f"{expected} review source changed"):
        score_review(directory, project_root=root, wiki_root=wiki)
    assert score_review(directory)["source_integrity"]["status"] == "unchecked"


def test_legacy_missing_hash_still_scores_unchecked_but_malformed_hash_is_rejected(tmp_path, source):
    root, wiki = source
    directory = tmp_path / "review"
    prepare_review(root, wiki, directory, seed="sample", sessions=1, topics=0)
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    sample = manifest["samples"]["summary"][0]
    sample.pop("raw_sha256")
    _write_json(path, manifest)
    assert score_review(directory)["source_integrity"] == {"status": "unchecked"}
    with pytest.raises(ValueError, match="missing raw_sha256"):
        score_review(directory, project_root=root)
    sample["raw_sha256"] = "not-a-hash"
    _write_json(path, manifest)
    with pytest.raises(ValueError, match="invalid raw_sha256"):
        score_review(directory)
    manifest["schema_version"] = True
    _write_json(path, manifest)
    with pytest.raises(ValueError, match="not a quality review manifest"):
        score_review(directory)


def test_revalidation_rejects_path_outside_trusted_source_root(tmp_path, source):
    root, wiki = source
    directory = tmp_path / "review"
    prepare_review(root, wiki, directory, seed="sample", sessions=0, topics=1)
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    sample = manifest["samples"]["wiki"][0]
    outside = tmp_path / "outside.md"
    outside.write_bytes((wiki / sample["artifact"]).read_bytes())
    sample["artifact"] = "../outside.md"
    _write_json(path, manifest)
    with pytest.raises(ValueError, match="unsafe wiki review source"):
        score_review(directory, wiki_root=wiki)


def test_revalidation_rejects_changed_report_or_manifest_labels(tmp_path):
    directory = tmp_path / "review"
    report = tmp_path / "retrieval.json"
    original = {"per_query": [{"id": "synthetic", "split": "holdout", "category": "no_answer"}]}
    _write_json(report, original)
    prepare_review(tmp_path / "project", None, directory, seed="sample", sessions=0, topics=0, retrieval_report=report)
    _write_json(report, {"per_query": [{"id": "unrelated", "split": "holdout", "category": "no_answer"}]})
    with pytest.raises(ValueError, match="retrieval review source changed"):
        score_review(directory, retrieval_report=report)
    _write_json(report, original)
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["samples"]["answers"][0]["category"] = "unrelated"
    _write_json(path, manifest)
    with pytest.raises(ValueError, match="retrieval query labels differ"):
        score_review(directory, retrieval_report=report)


def test_threshold_failures_report_named_checks(tmp_path, source):
    directory = tmp_path / "review"
    prepare_review(*source, directory, seed="sample")
    rows = _summary_scores(30)
    rows[0] = ["completed", 10, 8, 0, 0, 1, 0]
    rows[2] = ["blocked", 0, 0, 1, 1, 0, 1]
    _fill(directory, "summary", rows)
    _fill(directory, "wiki", [[20, 18, 3, 4, 4, 4, 4, 1, 1]] * 10)
    result = score_review(directory)
    assert result["summary"]["acceptance"]["status"] == result["wiki"]["acceptance"]["status"] == "failed"
    for field in ("decision_recall", "next_step_miss", "invented_next_on_completed", "unsupported_completion"):
        assert result["summary"]["acceptance"]["checks"][field] is False
    for field in ("claim_support", "faithfulness", "critical_errors", "lost_edits"):
        assert result["wiki"]["acceptance"]["checks"][field] is False


@pytest.mark.parametrize("sessions, topics", [(29, 9), (30, 10), (31, 11)])
def test_insufficient_missing_or_unscored_evidence(tmp_path, source, sessions, topics):
    directory = tmp_path / "review"
    prepare_review(*source, directory, seed="sample", sessions=sessions, topics=topics)
    rows = _summary_scores(min(sessions, 30))
    wiki_scores = [[20, 19, 4, 4, 4, 4, 4, 0, 0]] * min(topics, 10)
    if sessions == 30:
        rows = [["active", 0, 0, 0, 0, 0, 0]] * sessions
        wiki_scores = [[0, 0, 4, 4, 4, 4, 4, 0, 0]] * topics
    _fill(directory, "summary", rows)
    _fill(directory, "wiki", wiki_scores)
    result = score_review(directory)
    for kind in ("summary", "wiki"):
        acceptance = result[kind]["acceptance"]
        assert acceptance["status"] == "insufficient_evidence"
        assert acceptance["checks"]["minimum_reviewed"] is (sessions != 29)
        assert acceptance["checks"]["all_samples_reviewed"] is (sessions != 31)
    if sessions == 30:
        assert result["summary"]["acceptance"]["checks"]["decision_recall"] is None
        assert result["summary"]["acceptance"]["checks"]["next_step_miss"] is None
        assert result["summary"]["acceptance"]["checks"]["invented_next_on_completed"] is None
        assert result["wiki"]["acceptance"]["checks"]["claim_support"] is None


@pytest.mark.parametrize("kind, field", [("summary", "id"), ("summary", "raw"), ("wiki", "artifact")])
def test_duplicate_manifest_entries_are_rejected(tmp_path, source, kind, field):
    directory = tmp_path / "review"
    prepare_review(*source, directory, seed="sample")
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    entries = manifest["samples"][kind]
    entries[1][field] = entries[0][field]
    _write_json(path, manifest)
    with pytest.raises(ValueError, match=f"duplicate {kind} sample {field}"):
        score_review(directory)


def test_duplicate_answer_query_cannot_increase_sample_size(tmp_path):
    directory = tmp_path / "review"
    report = tmp_path / "retrieval.json"
    query = {"id": "same-query", "split": "holdout", "category": "no_answer"}
    _write_json(report, {"per_query": [query, query]})
    with pytest.raises(ValueError, match="duplicate answers sample query_id"):
        prepare_review(tmp_path / "project", None, directory, seed="sample", sessions=0, topics=0, retrieval_report=report)
    assert not directory.exists()


def test_duplicate_paired_topic_cannot_increase_sample_size(tmp_path, source):
    _, wiki = source
    directory = tmp_path / "review"
    prepare_wiki_comparison(wiki, wiki, directory, seed="sample", topics=2)
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    first, second = manifest["samples"]
    second["topic"] = first["topic"]
    _write_json(path, manifest)
    with pytest.raises(ValueError, match="duplicate paired wiki sample topic"):
        score_wiki_comparison(directory)


@pytest.mark.parametrize("missing", ["score", "holdout_split", "no_answer_category", None])
def test_acceptance_uses_reviewed_holdout_answers(tmp_path, missing):
    directory = tmp_path / "review"
    report = tmp_path / "answer-retrieval-report.json"
    holdout = [
        {"id": f"question-{i}", "split": "holdout", "category": "no_answer" if i < 5 else "task_resumption"}
        for i in range(30)
    ]
    if missing == "holdout_split":
        for row in holdout:
            row.pop("split")
    if missing == "no_answer_category":
        for row in holdout:
            row["category"] = "task_resumption"
    development = {"id": "development", "split": "development", "category": "no_answer"}
    _write_json(report, {"per_query": [development, *holdout]})
    prepare_review(tmp_path / "project", None, directory, seed="sample", sessions=0, topics=0, retrieval_report=report)
    _fill(directory, "answers", [[1], *([[0]] * (29 if missing == "score" else 30))])
    result = score_review(directory)
    assert result["review_provenance"]["status"] == "unverified"
    answers = result["answers"]
    assert "separately generated answers" in answers["review_evidence"]
    assert answers["wrong_confirmation"]["numerator"] == 1
    assert answers["acceptance"]["status"] == ("insufficient_evidence" if missing else "passed")
    if missing is None:
        assert answers["holdout"]["wrong_confirmation_no_answer"] == {"numerator": 0, "denominator": 5, "value": 0}
        _fill(directory, "answers", [[0], [1], *([[0]] * 29)])
        result = score_review(directory)["answers"]
        assert result["acceptance"]["status"] == "failed"
        assert result["holdout"]["wrong_confirmation_no_answer"]["numerator"] == 1


@pytest.mark.parametrize("skip", ["wiki", "summary"])
def test_cli_prepares_without_unselected_source(tmp_path, source, capsys, skip):
    root, wiki = source
    if skip == "wiki":
        args = ["--project-root", str(root), "--topics", "0"]
    else:
        args = ["--project-root", str(tmp_path / "missing"), "--wiki-root", str(wiki), "--sessions", "0"]
    directory = tmp_path / "review"
    assert main(["quality-review", "prepare", "--output", str(directory), *args]) == 0
    assert json.loads(capsys.readouterr().out)["samples"][skip] == 0
    assert main(["quality-review", "score", "--directory", str(directory)]) == 0
    result = json.loads(capsys.readouterr().out)[skip]
    assert result["reviewed"] == {"numerator": 0, "denominator": 0, "value": None}
    assert result["acceptance"]["status"] == "insufficient_evidence"


@pytest.mark.parametrize(
    "args, message",
    [
        (["--sessions", "1"], "specify --wiki-root"),
        (["--sessions", "-1"], "sample counts must be nonnegative"),
        (["--sessions", "0", "--topics", "0"], "select sessions, wiki topics, or a retrieval report"),
    ],
)
def test_cli_rejects_invalid_sample_request(tmp_path, args, message):
    directory = tmp_path / "review"
    with pytest.raises(SystemExit, match=message):
        main(["quality-review", "prepare", "--output", str(directory), *args])
    assert not directory.exists()


def test_cli_rejects_empty_answer_only_report(tmp_path):
    directory = tmp_path / "review"
    report = tmp_path / "retrieval.json"
    _write_json(report, {"per_query": []})
    with pytest.raises(SystemExit, match="retrieval report has no queries"):
        main([
            "quality-review", "prepare", "--sessions", "0", "--topics", "0",
            "--output", str(directory), "--retrieval-report", str(report),
        ])
    assert not directory.exists()


def _fill_paired(directory: Path) -> None:
    path = directory / "wiki-paired.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    for row in rows[1:]:
        row[2:] = [20, 19, 4, 4, 4, 4, 4, 0, 0, "checked source excerpt", ""]
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows(rows)


@pytest.mark.parametrize("change", ["deleted", "renamed", "new_page", "same_root", "legacy_manifest"])
def test_paired_pass_requires_distinct_roots_and_before_topic_coverage(tmp_path, source, change):
    _, before = source
    after = before if change == "same_root" else tmp_path / "after"
    if after != before:
        after.mkdir()
        for page in before.glob("*.md"):
            if page.name == "topic-0.md" and change == "deleted":
                continue
            name = "renamed.md" if page.name == "topic-0.md" and change == "renamed" else page.name
            (after / name).write_bytes(page.read_bytes())
        if change == "new_page":
            (after / "new-topic.md").write_text("New page", encoding="utf-8")
    directory = tmp_path / "review"
    prepare_wiki_comparison(before, after, directory, seed="sample")
    if change == "legacy_manifest":
        path = directory / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["conditions"] = {"matching": "same relative durable page path", "topics": 10}
        _write_json(path, manifest)
    _fill_paired(directory)
    result = score_wiki_comparison(directory)
    assert result["review_provenance"]["status"] == "unverified"
    assert result["acceptance"]["status"] == ("passed" if change == "new_page" else "insufficient_evidence")
    assert result["paired_reviewed"] == 10
    assert result["stages"]["after"]["claim_support"]["value"] == 0.95
    assert result["acceptance_passed"] is (change == "new_page")
    inventory = result["topic_inventory"]
    assert inventory["missing_after_paths"] == (
        None if change == "legacy_manifest" else ["topic-0.md"] if change in {"deleted", "renamed"} else []
    )
    assert inventory["distinct_roots"] is (None if change == "legacy_manifest" else change != "same_root")


@pytest.mark.parametrize("kind", ["wiki", "wiki-paired"])
@pytest.mark.parametrize("malformed", ["duplicate_header", "extra_cells", "missing_score_cells"])
def test_malformed_review_csv_cannot_change_a_score(tmp_path, source, kind, malformed):
    directory = tmp_path / "review"
    if kind == "wiki":
        prepare_review(*source, directory, seed="sample", sessions=0)
        _fill(directory, kind, [[20, 19, 4, 4, 4, 4, 4, 0, 0]] * 10)
        score = score_review
    else:
        prepare_wiki_comparison(source[1], source[1], directory, seed="sample")
        _fill_paired(directory)
        score = score_wiki_comparison
    path = directory / f"{kind}.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    if malformed == "duplicate_header":
        rows[0][-1] = WIKI_FIELDS[-1]
        for row in rows[1:]:
            row[-1] = "0"
    elif malformed == "extra_cells":
        rows[1].append("unexpected")
    else:
        lost_edits = rows[0].index(WIKI_FIELDS[-1])
        rows[1] = rows[1][:lost_edits]
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows(rows)
    with pytest.raises(ValueError, match="review (header|row)"):
        score(directory)


def test_missing_raw_path_does_not_hide_an_eligible_session(tmp_path, source):
    root, _ = source
    ledger = root / "data/index/session_ledger.json"
    records = json.loads(ledger.read_text(encoding="utf-8"))
    records["session_finalize"]["session-0"]["artifact_paths"] = {}
    _write_json(ledger, records)
    directory = tmp_path / "review"
    result = prepare_review(root, None, directory, seed="sample", topics=0)
    assert result["samples"]["summary"] == 30


@pytest.mark.parametrize(
    "bad_report",
    [
        [{"id": "query", "category": "no_answer"}],
        {"per_query": [{"id": "query", "category": ["no_answer"], "split": "holdout"}]},
        {"per_query": [{"id": "query", "category": "no_answer", "split": "unknown"}]},
    ],
)
def test_cli_refuses_malformed_retrieval_report_before_creating_sheet(tmp_path, bad_report):
    directory = tmp_path / "review"
    report = tmp_path / "bad-retrieval.json"
    report.write_text(json.dumps(bad_report), encoding="utf-8")
    with pytest.raises(SystemExit, match="quality-review: invalid .*retrieval"):
        main([
            "quality-review", "prepare", "--sessions", "0", "--topics", "0",
            "--output", str(directory), "--retrieval-report", str(report),
        ])
    assert not directory.exists()


def test_scoring_tolerates_missing_optional_notes_and_whitespace(tmp_path, source):
    directory = tmp_path / "review"
    prepare_review(*source, directory, seed="sample", topics=0)
    path = directory / "summary.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    rows[1][1:-1] = [" completed ", 10, 9, 0, 0, 0, 0]
    rows[2][1:-1] = [" "] * (len(rows[2]) - 2)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows([rows[0], *(row[:-1] for row in rows[1:])])
    summary = score_review(directory)["summary"]
    assert summary["reviewed"]["numerator"] == 1
    assert summary["state_counts"]["completed"] == 1
