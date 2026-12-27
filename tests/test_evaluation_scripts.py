from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


@pytest.mark.parametrize(("script", "fixture"), [
    ("evaluate_independent_recall", "independent_recall/corpus.json"),
    ("evaluate_episode_quality", "episode_quality/development.json"),
])
def test_reject_different_build_before_import(tmp_path, script, fixture):
    wrong = tmp_path / "fake.whl"
    wrong.write_bytes(b"not the candidate")
    fixture_path = ROOT / "tests" / "fixtures" / fixture
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / f"{script}.py"), "--fixture", str(fixture_path),
         "--expect-sha256", sha256(fixture_path.read_bytes()).hexdigest(), "--wheel", str(wrong),
         "--expect-wheel-sha256", "a" * 64],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 2
    assert "Wheel SHA-256 mismatch" in result.stderr


def test_supplementary_checks_do_not_hide_a_failed_route_or_empty_denominator():
    code = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))
    check = code["check_evidence"]
    ratio = code["ratio"]

    def surface():
        return {"overall": {
            "recall_at_5": ratio(7, 10), "labelled_conflict_at_5": ratio(0, 5),
            "unavailable_nonempty_without_acknowledgement": ratio(0, 5),
        }}

    routes = {name: {"selected": surface(), "preview": surface(), "differing_repeat_query_ids": []}
              for name in ("conversation", "knowledge")}
    assert not check(routes, repeats=2)
    assert len(check(routes, repeats=1)) == 2
    routes["conversation"]["preview"]["overall"]["recall_at_5"] = ratio(6, 10)
    routes["knowledge"]["selected"]["overall"]["labelled_conflict_at_5"] = ratio(1, 5)
    key = "unavailable_nonempty_without_acknowledgement"
    routes["knowledge"]["preview"]["overall"][key] = ratio(0, 0)
    routes["knowledge"]["differing_repeat_query_ids"] = ["q-01"]
    results = check(routes, repeats=2)
    assert results["conversation"] == ["preview.recall_at_5"]
    assert set(results["knowledge"]) == {"repeatability", f"preview.{key}", "selected.labelled_conflict_at_5"}


def _completed_case():
    return {
        "id": "receipt", "language": "en", "features": [], "state": "completed",
        "messages": [["user", "Upload the signed receipt."], ["assistant", "Uploaded the signed receipt."]],
        "state_ids": [[2]],
    }


@pytest.mark.parametrize("state_ids", [[[]], [[True]], [[2, 2]], [[3]], ["2"]])
def test_episode_fixture_requires_nonempty_integer_evidence_sets(state_ids):
    code = runpy.run_path(str(SCRIPTS / "evaluate_episode_quality.py"))
    case = _completed_case()
    case["state_ids"] = state_ids
    with pytest.raises(ValueError, match="Invalid state evidence"):
        code["validate_fixture"]({"split": "development", "cases": [case]})


def test_episode_state_rejects_boolean_and_empty_evidence():
    score = runpy.run_path(str(SCRIPTS / "evaluate_episode_quality.py"))["score"]
    case = _completed_case()
    case["state_ids"] = [[1]]
    heading = "Work state: completed (evidence IDs: {})"
    assert score(case, {}, heading.format("[1]"))["state_recovered_with_evidence"]
    for evidence in ("[true]", "[]", "[not json]", "{}"):
        result = score(case, {}, heading.format(evidence))
        assert not result["state_recovered_with_evidence"]
        assert result["unsupported_completion_evidence"]
    result = score(case, {}, heading.format("[1]") + "\n" + heading.format("[]"))
    assert not result["state_recovered_with_evidence"]
    assert result["unsupported_completion_evidence"]


def test_unknown_state_can_explicitly_have_no_evidence():
    code = runpy.run_path(str(SCRIPTS / "evaluate_episode_quality.py"))
    case = _completed_case() | {"state": "unknown", "state_ids": [[]]}
    code["validate_fixture"]({"split": "development", "cases": [case]})
    heading = "Work state: unknown (evidence IDs: {})"
    assert code["score"](case, {}, heading.format("[]"))["state_recovered_with_evidence"]
    assert not code["score"](case, {}, heading.format("[malformed]"))["state_recovered_with_evidence"]


def test_episode_label_cannot_take_evidence_from_another_item_with_the_same_visible_prefix():
    code = runpy.run_path(str(SCRIPTS / "evaluate_episode_quality.py"))
    case = _completed_case()
    case["decisions"] = [["Preserve the signed receipt", [2]]]
    brief = {"episode_recovery": {"decisions": [
        {"text": "Preserve the signed receipt from the test account.", "message_ids": [1]},
        {"text": "Preserve the signed receipt from the production account.", "message_ids": [2]},
    ]}}
    context = "Work state: completed (evidence IDs: [2])\nDecisions:\n- Preserve the signed receipt from…"
    assert code["score"](case, brief, context)["decision_findings"][0]["result"] == "wrong_or_missing_evidence"
    context = context.replace("from…", "from the production account.")
    assert code["score"](case, brief, context)["decision_findings"][0]["result"] == "recovered"


@pytest.fixture
def episode_gate_cases():
    complete = _completed_case() | {"decisions": [["Uploaded the signed receipt.", [2]]]}
    active = {
        "id": "recheck", "language": "en", "features": [], "state": "active", "state_ids": [[2]],
        "messages": [
            ["user", "Check the service."], ["tool", "Initial check passed.", 0],
            ["assistant", "Re-run the live check."],
        ],
        "actions": [["Re-run the live check.", [3]]],
        "stale_decisions": ["Use the retired endpoint."], "stale_actions": ["Restart the retired service."],
    }
    unknown = {
        "id": "notes", "language": "en", "features": [], "state": "unknown", "state_ids": [[]],
        "messages": [["user", "What is the retry policy?"], ["assistant", "The reference permits two retries."]],
    }

    def view(state, ids, *items):
        return {"episode_recovery": {
            "state": state, "state_evidence": ids,
            "episodes": [{"superseded": False, "summary": {"items": list(items)}}],
        }}

    return [
        (complete, view("completed", [2],
                        {"kind": "decision", "text": "Uploaded the signed receipt.", "message_ids": [2]}),
         "Work state: completed (evidence IDs: [2])\nDecisions:\n- Uploaded the signed receipt."),
        (active, view("active", [2],
                      {"kind": "next", "text": "Re-run the live check.", "message_ids": [3]}),
         "Work state: active (evidence IDs: [2])\nNext actions:\n- Re-run the live check."),
        (unknown, view("unknown", []), "Work state: unknown (evidence IDs: [])"),
    ]


@pytest.mark.parametrize("fault", [
    "missing state", "missing projection", "no current episode", "inconsistent evidence", "missing case", "duplicate case",
    "stale decision", "stale action",
])
def test_episode_gate_does_not_pass_missing_or_stale_recovery(episode_gate_cases, fault):
    score_and_gate = runpy.run_path(str(SCRIPTS / "evaluate_episode_quality.py"))
    score, aggregate = score_and_gate["score"], score_and_gate["aggregate"]
    complete, active, unknown = episode_gate_cases
    expected_ids = {case["id"] for case, _, _ in episode_gate_cases}
    healthy = aggregate([score(*case) for case in episode_gate_cases], expected_case_ids=expected_ids)
    assert healthy["synthetic_thresholds_met"]

    if fault == "missing state":
        unknown = (*unknown[:2], "")
    elif fault == "missing projection":
        unknown = (unknown[0], {}, unknown[2])
    elif fault == "no current episode":
        unknown[1]["episode_recovery"]["episodes"][0]["superseded"] = True
    elif fault == "inconsistent evidence":
        active[1]["episode_recovery"]["state_evidence"] = [1]
    elif fault == "stale decision":
        active = (*active[:2], active[2] + "\nDecisions:\n- Use the retired endpoint.")
    elif fault == "stale action":
        active = (*active[:2], active[2] + "\n- Restart the retired service.")

    rows = [score(*complete), score(*active)]
    if fault == "duplicate case":
        rows.append(score(*complete))
    elif fault != "missing case":
        rows.append(score(*unknown))
    report = aggregate(rows, expected_case_ids=expected_ids)
    assert report["decision_recovery"]["rate"] == 1
    assert report["incomplete_session_next_miss"]["rate"] == 0
    assert not report["synthetic_thresholds_met"]


def test_conversation_evidence_rejects_an_ambiguous_text_match():
    code = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))
    detail = SimpleNamespace(
        metadata={"reference": "receipt#3"},
        content="Request: Where is the receipt?\n[2026-10-01 assistant <- match]\nStore the signed receipt.",
    )
    sessions = {"receipt": {"turns": [
        ["Where is the receipt?", "STORE THE SIGNED RECEIPT."],
        ["WHERE IS THE RECEIPT?", "Store the signed receipt."],
    ]}}
    message_ids = {("receipt", 1): 2, ("receipt", 2): 4}
    assert not code["conversation_evidence"](detail, sessions, message_ids).source_refs
    assert code["conversation_evidence"](detail, sessions, message_ids, {("receipt", 3): 4}).source_refs == {
        ("receipt", 4),
    }
    assert not code["conversation_evidence"](detail, sessions, message_ids, {("receipt", 3): 3}).source_refs


def test_conversation_passage_identity_comes_from_the_index(tmp_path):
    read_ids = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))["conversation_passage_ids"]
    index = tmp_path / "with spaces.sqlite"
    with sqlite3.connect(index) as db:
        db.execute("CREATE TABLE passages (session TEXT, role TEXT, position INTEGER)")
    assert read_ids(index) is None
    with sqlite3.connect(index) as db:
        db.execute("ALTER TABLE passages ADD COLUMN message_id INTEGER")
        db.executemany("INSERT INTO passages VALUES (?, ?, ?, ?)", [
            ("receipt", "user", 0, 1), ("receipt", "assistant", 1, 2),
            ("receipt", "assistant", 2, 2), ("receipt", "assistant", 3, None),
        ])
    assert read_ids(index) == {("receipt", 1): 2, ("receipt", 2): 2}


@pytest.mark.parametrize("bad_label", [{"turn": True}, {"anchors": "signed"}, {"anchors": [True]}])
def test_recall_fixture_rejects_malformed_evidence_labels(tmp_path, bad_label):
    read = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))["load_fixture"]
    row = {"session": "receipt", "turn": 1, "anchors": ["signed"]}
    fixture = tmp_path / "invalid.json"
    fixture.write_text(json.dumps({
        "sessions": [{
            "id": "receipt", "workspace": "archive", "at": "2026-10-01T00:00:00+00:00",
            "title": "Receipt archive", "turns": [["Where is the receipt?", "Store the signed receipt."]],
        }],
        "questions": [{"id": "q-01", "text": "Where is the receipt?", "requires": [row | bad_label]}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="evidence"):
        read(fixture)


def test_untitled_fixture_can_be_finalized_without_copying_a_label_or_leaking_the_question_id(tmp_path):
    script = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))
    data = {
        "sessions": [{
            "id": "private-hint", "workspace": "archive", "at": "2026-10-01T00:00:00+00:00",
            "turns": [["Which copy?", "Store the signed receipt."]],
        }],
        "questions": [{"id": "q-01", "text": "Which receipt?", "category": "resume",
                       "requires": [{"session": "private-hint", "turn": 1, "anchors": ["signed"]}]}],
    }
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    loaded, fingerprint = script["load_fixture"](path)
    roots, _ = script["finalize_sessions"](loaded["sessions"], tmp_path)
    raw, = (roots["project_root"] / "data/exports/raw").rglob("*.json")
    assert json.loads(raw.read_bytes())["session"]["title"] == "(untitled)"
    assert fingerprint == sha256(path.read_bytes()).hexdigest()
    data["sessions"][0]["title"] = ["not", "text"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="title"):
        script["load_fixture"](path)


def test_opaque_session_ids_replace_only_session_keys_and_evidence_references():
    script = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))
    remap = script["with_opaque_session_ids"]
    base = {"workspace": "receipt-desk", "at": "2026-10-01T00:00:00+00:00"}
    data = {
        "sessions": [
            base | {"id": "receipt-old", "title": "receipt-old", "turns": [["Where?", "In the queue."]]},
            base | {"id": "receipt-new", "turns": [["receipt-new", "No receipt exists."]]},
        ],
        "questions": [
            {"id": "find-receipt", "category": "correction", "text": "What did receipt-new say?",
             "requires": [{"session": "receipt-new", "turn": 1, "anchors": ["No receipt"]}],
             "conflicts": [{"session": "receipt-old", "turn": 1, "anchors": ["In the queue"]}]},
            {"id": "receipt-amount", "category": "unavailable", "text": "How much was it?", "unavailable": "unknown",
             "acknowledges": [{"session": "receipt-new", "turn": 1, "anchors": ["No receipt exists"]}]},
        ],
    }
    original = json.dumps(data)
    masked = remap(data)
    older, newer = [row["id"] for row in masked["sessions"]]
    assert older != newer
    assert all(str(UUID(value)) == value and UUID(value).version == 5 for value in (older, newer))
    assert masked == remap(json.loads(original))
    assert masked["sessions"] == [data["sessions"][0] | {"id": older}, data["sessions"][1] | {"id": newer}]
    correction, unknown = data["questions"]
    assert masked["questions"] == [
        correction | {"requires": [correction["requires"][0] | {"session": newer}],
                      "conflicts": [correction["conflicts"][0] | {"session": older}]},
        unknown | {"acknowledges": [unknown["acknowledges"][0] | {"session": newer}]},
    ]
    assert json.dumps(data) == original


@pytest.mark.parametrize("opaque", [False, True])
def test_recall_cli_reports_id_mode_original_digest_and_hybrid_document_count(tmp_path, monkeypatch, capsys, opaque):
    from agent_context_substrate.search_index import fts5_trigram_available

    if not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram tokenizer is unavailable")
    script = SCRIPTS / "evaluate_independent_recall.py"
    data = {"sessions": [{
        "id": "spool-status", "workspace": "worker-queue", "at": "2026-10-01T00:00:00+00:00",
        "turns": [["Why did SPOOL_ORDER_CHANGED appear?", "SPOOL_ORDER_CHANGED means the dispatch order is stale."]],
    }], "questions": [{
        "id": "spool-error", "category": "error-symbol", "text": "What does SPOOL_ORDER_CHANGED mean?",
        "requires": [{"session": "spool-status", "turn": 1, "anchors": ["dispatch order is stale"]}],
    }]}
    raw = json.dumps(data).encode("utf-8")
    fixture = tmp_path / "spool.json"
    fixture.write_bytes(raw)
    fingerprint = sha256(raw).hexdigest()
    args = [str(script), "--fixture", str(fixture), "--expect-sha256", fingerprint,
            "--routes", "knowledge-hybrid", "conversation", "--details"]
    if opaque:
        args.append("--opaque-session-ids")
    monkeypatch.setattr(sys, "argv", args)
    assert runpy.run_path(str(script))["main"]() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["fixture_sha256"] == fingerprint
    assert report["session_id_mode"] == ("opaque-uuid5-v1" if opaque else "fixture")
    assert fixture.read_bytes() == raw
    hybrid = report["routes"]["knowledge-hybrid"]
    assert hybrid["fts_index"]["documents"] == 0
    assert "no candidates" in hybrid["fts_index"]["limitation"]
    for route in report["routes"].values():
        result, = route["questions"]
        assert result["id"] == "spool-error"
        assert result["selected"]["first_rank"] == result["preview"]["first_rank"] == 1


def test_summary_evidence_requires_an_unambiguous_item_and_valid_source_pointer():
    code = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))
    assert code["codex_refs"](["codex-thread:receipt#messages=1,,2"]) == frozenset()
    hit = SimpleNamespace(source_type="micro_summary", provenance=["codex-thread:receipt#messages=2,4"])
    assistant_refs = frozenset({("receipt", 2), ("receipt", 4)})
    row = {
        "micro_id": "item-1", "summary": "Store the signed receipt.", "request": "Discard the old receipt?",
        "provenance": {"source": "codex", "session_id": "receipt", "message_ids": [1, 2]},
    }
    detail = SimpleNamespace(
        metadata={"item_id": "item-1"},
        content=json.dumps({"micro_summaries": [row]}),
    )
    evidence = code["knowledge_evidence"](hit, detail, assistant_refs)
    assert evidence.source_refs == {("receipt", 2)}
    assert "discard" not in evidence.text
    detail.content = json.dumps({"micro_summaries": [row, row | {"summary": "Discard the signed receipt."}]})
    assert not code["knowledge_evidence"](hit, detail, assistant_refs).source_refs
    row["provenance"]["message_ids"].append(4)
    detail.content = json.dumps({"micro_summaries": [row]})
    assert not code["knowledge_evidence"](hit, detail, assistant_refs).source_refs


@pytest.mark.parametrize("label,key", [("requires", "first_rank"), ("conflicts", "conflict_rank"),
                                       ("acknowledges", "acknowledgement_rank")])
def test_recall_labels_must_be_supported_by_the_selected_message(label, key):
    code = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))
    message_ids = {("receipt", 1): 2, ("receipt", 2): 4}
    assistant_refs = frozenset({("receipt", 2), ("receipt", 4)})
    row = {"session": "receipt", "turn": 2, "anchors": ["Keep the signed receipt"]}
    query = {"id": "q-01", "category": "proof", label: [row]}
    hit = SimpleNamespace(source_type="micro_summary", provenance=["codex-thread:receipt#messages=2,3,4"],
                          snippet="Keep the signed receipt")
    detail = SimpleNamespace(metadata={"source_ref": "codex-thread:receipt#messages=2,3,4", "evidence_message_ids": [2, 3, 4]},
                             content="[2] Keep the signed receipt.\n[3] Keep the signed receipt.\n[4] Keep the unsigned receipt.")
    evidence = code["knowledge_evidence"](hit, detail, assistant_refs)
    assert evidence.source_refs == assistant_refs
    result = code["score_question"](query, [hit], [evidence], message_ids)
    assert result["selected"][key] is None and result["preview"][key] is None

    query[label] = [row | {"turn": 1}]
    result = code["score_question"](query, [hit], [evidence], message_ids)
    assert result["selected"][key] == result["preview"][key] == 1

    hit.source_type = "packet"
    evidence = code["knowledge_evidence"](hit, detail, assistant_refs)
    result = code["score_question"](query, [hit], [evidence], message_ids)
    assert result["selected"][key] is None and result["preview"][key] is None
    assert result["hits_without_turn_attribution"] == 1


def test_recall_and_unavailable_metrics_ignore_evidence_after_rank_five():
    code = runpy.run_path(str(SCRIPTS / "evaluate_independent_recall.py"))
    row = {"session": "receipt", "turn": 1, "anchors": ["signed receipt"]}
    query = {"id": "q-01", "category": "reasoning", "requires": [row], "conflicts": [row]}
    message_ids = {("receipt", 1): 2}
    body = "store the signed receipt."
    hits = [SimpleNamespace(snippet=body)] * 6
    unmatched = code["TextEvidence"](frozenset(), "")
    true_evidence = code["TextEvidence"](frozenset({("receipt", 2)}), body)
    opened = [unmatched] * 5 + [true_evidence]
    for label in ("preview", "selected"):
        score = code["score_question"](query, hits, opened, message_ids)[label]
        assert score["first_rank"] is None
        assert score["required_at_5"] == 0
        assert score["conflict_rank"] is None
        unavailable = {"id": "q-02", "category": "unavailable", "unavailable": "unknown", "acknowledges": [row]}
        assert code["score_question"](unavailable, hits, opened, message_ids)[label]["acknowledgement_rank"] is None
