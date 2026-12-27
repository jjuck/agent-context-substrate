from __future__ import annotations

import json

import pytest

from agent_context_substrate.finalize_artifacts import FinalizeArtifactOptions, build_finalize_artifacts
from agent_context_substrate import evidence_scope
from agent_context_substrate.evidence_scope import EvidenceScope, measurement_mask
from agent_context_substrate.ledger import SessionLedger
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.search_index import fts5_trigram_available, rebuild_search_index
from agent_context_substrate.session_bundle import SessionBundle, SessionMessage


@pytest.fixture(params=("knowledge", "conversation"))
def session_search(tmp_path, request):
    mode = request.param
    if mode == "conversation" and not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required for conversation search")
    paths = HarnessPaths(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    paths.ensure_project_dirs()

    def run(question, answer, *queries):
        name = "latency-check"
        session = SessionBundle(name, [
            SessionMessage(1, "user", question, {"timestamp": "2026-05-01T10:00:00Z"}),
            SessionMessage(2, "assistant", answer, {"timestamp": "2026-05-01T10:01:00Z"}),
        ], source="codex", title="Lumen latency check")
        raw = paths.exports_dir / "raw" / f"{name}.json"
        raw.parent.mkdir(parents=True)
        raw.write_text(json.dumps(session.to_raw_bundle()), encoding="utf-8")
        build_finalize_artifacts(
            session_bundle=session, raw_export_path=raw, paths=paths,
            options=FinalizeArtifactOptions(session_id=name, packet_id=name, macro_context="latency checks"),
        )
        SessionLedger(paths.index_dir / "session_ledger.json").mark_completed(
            session_id=name, pipeline="session_finalize", artifact_paths={"raw_export_path": str(raw)},
        )
        return [search_knowledge(query, project_root=paths.project_root, wiki_root=paths.wiki_root,
                                 mode=mode, backend="lexical") for query in queries]

    return run


def _preview(hits):
    return "\n".join(f"{hit.title}\n{hit.snippet}" for hit in hits)


@pytest.mark.parametrize(("request_text", "answer", "expected"), [
    ("4번 펌프의 동작 시간", "회당 14초입니다.", "14초"),
    ("4번 펌프의 동작 시간", "5번 펌프는 39초입니다.", ""),
    ("펌프 점검", "4번 펌프는 미측정, 5번 펌프는 39초입니다.", ""),
    ("펌프 점검", "4번 펌프는 14초이고 5번 펌프는 39초입니다.", "14초"),
    ("펌프 점검", "4번과 5번은 모두 14초입니다.", "14초"),
])
def test_numbered_subject_cannot_take_a_value_from_another_device(request_text, answer, expected):
    result = EvidenceScope.parse("4 번 펌프의 동작 시간은 몇 초?").focus(answer, request=request_text)
    if expected:
        assert expected in result and "39초" not in result
    else:
        assert not result


@pytest.mark.parametrize("query", ["3번 중", "3번 반복", "3번 실행", "3회", "3건", "3턴", "3 events"])
def test_a_trial_count_does_not_identify_an_instrument(query):
    scope = EvidenceScope.parse(f"{query} 지연은 몇 초?")
    assert scope.counts == {"3"}
    assert not scope.ordinals
    assert scope.focus("지연은 18초였다.")


@pytest.mark.parametrize(("question", "statement"), [
    ("how many dollars", "USD 1,234"), ("몇 달러", "$12.50"),
    ("in milliseconds", "14.5 milliseconds"), ("몇 초", "２초"),
    ("몇 건 중 몇 건", "8/13"), ("몇 명 중 몇 명", "10명 중 6명"),
    ("what percentage", "27 percent"), ("초당 몇 건", "초당 38건"),
    ("how many users", "4,100 users"), ("몇 턴", "7턴"), ("몇 개였지?", "19개"),
    ("몇 건", "연속 스캔 세 건"), ("몇 명", "참가자는 다섯 명이었어요"), ("몇 개?", "두 개"),
    ("몇 턴", "four turns"), ("how many records", "zero records"),
    ("how many users", "eleven active users"), ("how many events", "one event"),
    ("how many events", "1 event"), ("몇 명", "13 active members"), ("몇 건", "201 processed"),
    ("몇 MB", "61 MB"), ("몇 시", "20:30"), ("which row", "row #481"),
    ("용량이 얼마나", "85 GiB"), ("몇 GB", "5 gigabytes"),
])
def test_index_unit_mask_is_a_superset_of_supported_values(question, statement):
    scope = EvidenceScope.parse(question)
    assert scope.unit and scope.unit.search(statement)
    assert measurement_mask(statement) & scope.unit_bit


@pytest.mark.parametrize(("question", "text"), [
    ("몇 건", "강한 건조 시간"), ("몇 건", "한 건물의 입구"), ("몇 명", "한 명령 실행"),
    ("몇 개?", "한 개발자가 준비합니다"), ("몇 개?", "한 개월간 관찰합니다"),
    ("몇 명", "one group"), ("몇 건", "none reported"), ("몇 턴", "anyone turns up"),
])
def test_word_fragments_and_other_nouns_are_not_counts(question, text):
    assert not EvidenceScope.parse(question).focus(text)


def test_index_prefilter_keeps_every_full_unit_match_for_overlapping_units():
    values = [
        "USD 20.10", "$5", "13명 중 2명", "1/2", "1.5 MB", "row no. 99", "23:41", "초당 218건",
        "3.2%", "2 out of 3", "14 events per second", "70건/초", "4번째 행", "3 assigned operators",
        "6 test users", "18 unique people", "1 visitor", "17 requests", "1 error", "1 entry", "2 records",
        "4 İmported", "2 ımported", "31 ſeconds", "19 Kb", "２５ milliseconds", "4.8GiB", "17기가바이트",
        "sİx assigned users", "one two events", "ſıx rows", "네 턴", "한 건 중 두 건", "0원과 세 건",
        "uſd 2.50", "Row 12: three active users", "TWO IMPORTED", "새 기록 열 건", "4 개와 두 명",
    ]
    for text in [*values, " / ".join(values)]:
        expected = sum(bit for rule, bit in evidence_scope._UNIT_BITS.items() if rule.search(text))
        assert measurement_mask(text) == expected, text


@pytest.mark.parametrize(("query", "prompt", "answer", "unrelated"), [
    ("What is the Lumen 4-channel latency in milliseconds?", "Check Lumen latency",
     "Lumen 4-channel latency is pending. The 8-channel latency is 46 ms.", "46 ms"),
    ("What is Lumen 4-channel latency in milliseconds?", "Measure Lumen 4-channel latency",
     "We have the Lumen 4-channel board. Lumen 8-channel latency is 54 ms.", "54 ms"),
    ("What was Lumen production latency in milliseconds?", "Record Lumen production latency",
     "Northstar production latency is 43 ms. Lumen was not measured.", "43 ms"),
    ("What was Lumen production latency in milliseconds?", "Record Lumen production latency",
     "northstar production latency is 43 ms. Lumen was not measured.", "43 ms"),
    ("What is Lumen's approved production launch date?", "Lumen production launch",
     "Nacre launch was approved for 2026-10-13. Lumen has no date yet.", "2026-10-13"),
    ("What is Lumen's approved production launch date?", "Lumen production launch",
     "Lumen production launch approval pending for 2026-10-13.", "2026-10-13"),
    ("What is Lumen's production deployment date?", "Lumen production release",
     "Lumen production rollback was approved for 2026-10-13. Deployment did not occur.", "2026-10-13"),
    ("What is the Lumen error code?", "Check the Lumen boot.",
     "Lumen boot passed. Nacre reboot returned error code 421.", "421"),
    ("What is the Lumen production error code?", "Check Lumen production",
     "Lumen production worked, but staging returned error code 424.", "424"),
    ("Lumen 운영 오류 코드는 뭐야?", "Lumen 운영 서버 확인",
     "Lumen 운영 서버는 정상이고 스테이징에서 오류 코드 422가 나왔습니다.", "422"),
    ("What was the Lumen HTTP 503 failure rate?", "Check Lumen HTTP 503 rate",
     "Lumen HTTP 500 had a 7% failure rate.", "7%"),
    ("What percentage of Lumen requests returned HTTP 503?", "Check percentage of Lumen requests with HTTP 503",
     "Lumen HTTP 500 was the only error returned. The failure rate was 7%.", "7%"),
    ("What is the Lumen approved production deployment date?", "Confirm Lumen production deployment",
     "Lumen production deployment was approved on 2027-01-11.", "2027-01-11"),
    ("What was Lumen production latency in ms?", "Record Lumen production latency as 340 ms only if it passes.",
     "The check is pending. No measurement was made.", "340 ms"),
    ("What is Lumen production latency in ms?", "Review production latency",
     "Lumen production latency would be 90 ms if the check succeeds.", "90 ms"),
    ("What is Lumen production latency in ms?", "Review production latency",
     "Lumen never measured 41 ms in production.", "41 ms"),
])
def test_subject_and_status_must_apply_to_the_value(session_search, query, prompt, answer, unrelated):
    hits, = session_search(prompt, answer, query)
    assert unrelated not in _preview(hits)


@pytest.mark.parametrize(("query", "answer", "wanted", "other"), [
    ("What is the Lumen production error code?",
     "Lumen staging returned error code 425 and production returned error code 501.", "501", "425"),
    ("Lumen 운영 오류 코드는 뭐야?",
     "Lumen 스테이징에서 오류 코드 422가 나왔고, 운영 서버에서 오류 코드 503이 나왔습니다.", "503", "422"),
    ("What is the Lumen approved production deployment date?",
     "Lumen staging deployment was approved for 2027-01-11 and production deployment was approved for 2027-01-22.",
     "2027-01-22", "2027-01-11"),
    ("What was the Lumen HTTP 503 failure rate?",
     "Lumen HTTP 500 had a 7% failure rate, but Lumen HTTP 503 had a 9% failure rate.", "9%", "7%"),
])
def test_neighboring_literal_keeps_its_own_environment_or_response(session_search, query, answer, wanted, other):
    hits, = session_search("Check Lumen production deployment", answer, query)
    assert wanted in _preview(hits)
    assert other not in _preview(hits)


def test_approval_time_and_approved_event_date_are_not_interchangeable(session_search):
    launch, approval = session_search(
        "Confirm Lumen production deployment",
        "Lumen production deployment was approved on 2027-01-11 for rollout on 2027-01-22.",
        "What is the Lumen approved production deployment date?",
        "What date was the Lumen production deployment approved?",
    )
    assert "2027-01-22" in _preview(launch) and "2027-01-11" not in _preview(launch)
    assert "2027-01-11" in _preview(approval) and "2027-01-22" not in _preview(approval)


def test_two_measurements_and_supporting_explanation_are_not_mutually_exclusive(session_search):
    hits, = session_search(
        "Verify the Lumen shift",
        "Lumen opening was at 08:15. Lumen registered 28 new entries. We assigned 7 operators to Lumen.",
        "Lumen 근무는 몇 시에 시작했고 현장 인원은 몇 명이야?",
    )
    text = _preview(hits)
    assert "08:15" in text and "7 operators" in text and "28 new" not in text


def test_explicit_row_reference_keeps_the_reason_but_not_a_sibling_measurement(session_search):
    hits, = session_search(
        "Check the Lumen file",
        "The Lumen job failed at row 493. That row had a missing tag. Secondary stats 99 MB.",
        "Lumen은 어느 행이 문제였어?",
    )
    text = _preview(hits)
    assert "row 493" in text and "missing tag" in text and "99 MB" not in text


def test_count_in_preview_cannot_pick_up_qualifiers_or_metrics_from_other_sections(session_search):
    hits, = session_search(
        "이전 점검", "검색 비교 6개 완료.\n## 변환 검증\n기존 인용 링크 35개가 호환됩니다.\n기존 구독 8개 유지.",
        "새 형식으로 바꾼 뒤 기존 인용 링크는 몇 곳을 검사했어?",
    )
    assert "35개" in hits[0].snippet
    assert "8개" not in hits[0].snippet and "6개" not in hits[0].snippet


def test_count_keeps_a_same_topic_qualification_in_the_next_list_item(session_search):
    hits, = session_search(
        "변환 호환성 확인",
        "## 별도 시험\n- 시범 인용 링크 7개를 보존했습니다.\n\n"
        "## 운영 점검\n- 기존 인용 링크 35개가 호환됩니다.\n"
        "- 기존 링크는 목적지가 바뀌지 않아야 유지됩니다.\n- 기존 구독 8개 유지.",
        "새 형식으로 바꾼 뒤 기존 인용 링크는 몇 곳을 검사했고 어떤 조건에서 유지돼?",
    )
    text = hits[0].snippet
    assert "35개" in text and "목적지가 바뀌지 않아야" in text
    assert "7개" not in text and "8개" not in text


@pytest.mark.parametrize("other", [
    "- 기존 구독은 다음 달까지 유지됩니다.",
    "- 보조 링크 6개는 별도 유지 대상입니다.",
    "## 다른 시험\n- 기존 링크는 별도 유지 대상입니다.",
])
def test_count_does_not_absorb_other_subjects_metrics_or_sections(session_search, other):
    hits, = session_search(
        "변환 호환성 확인", "## 운영 점검\n- 기존 인용 링크 35개가 호환됩니다.\n" + other,
        "새 형식으로 바꾼 뒤 기존 인용 링크는 몇 곳을 검사했고 어떤 조건에서 유지돼?",
    )
    assert "35개" in hits[0].snippet and "유지" not in hits[0].snippet


def test_shorter_product_is_not_a_hit_for_a_longer_product_prefix(session_search):
    hits, = session_search(
        "Investigate the issue", "SolacePlus disconnects because its certificate expired.",
        "Why does Solace disconnect?",
    )
    assert not hits


def test_named_environment_cannot_be_inferred_from_a_generic_button(session_search):
    hits, = session_search("Reset Solace pairing", "Reset pairing by pressing the red button.",
                           "Which button resets Solace pairing on mobile?")
    assert not hits


def test_english_request_at_the_start_of_a_sentence_is_not_a_product(session_search):
    hits, = session_search("New installation", "Next step is copying the deployment manifest.",
                           "Resume deployment. Describe the next step.")
    assert "manifest" in _preview(hits)


def test_named_subject_in_the_request_allows_a_short_observation(session_search):
    latency, error = session_search(
        "Check the Solace reader in production", "Measured 36 ms. Returned error code 424.",
        "What was the Solace production latency in ms?", "Which error code did Solace return?",
    )
    assert "36 ms" in _preview(latency)
    assert "424" in _preview(error)


def test_paper_timing_does_not_certify_electronic_delivery(session_search):
    hits, = session_search(
        "Solace kiosk audit",
        "The Solace kiosk printout took 9 seconds. We did not test email delivery.",
        "How long does Solace kiosk email delivery take?",
    )
    assert "9 seconds" not in _preview(hits)
    assert "did not test email delivery" in _preview(hits)


def test_a_request_cannot_relabel_an_explicitly_different_channel(session_search):
    hits, = session_search(
        "How long does Solace kiosk email delivery take?",
        "The Solace kiosk printout took 9 seconds.",
        "How long does Solace kiosk email delivery take?",
    )
    assert "9 seconds" not in _preview(hits)


def test_two_durations_in_one_sentence_are_scoped_to_the_requested_channel(session_search):
    hits, = session_search(
        "Measure Solace delivery.",
        "Solace paper delivery took 16 seconds, but Solace email delivery took 3 seconds.",
        "How long did Solace email delivery take?",
    )
    assert "3 seconds" in _preview(hits) and "16 seconds" not in _preview(hits)


@pytest.mark.parametrize(("statement", "query"), [
    ("Orchid production and staging latency were both 12 ms.", "Orchid production latency in ms?"),
    ("Orchid p50 and p95 both measured 12 ms.", "Orchid p50 latency in ms?"),
])
def test_explicit_shared_values_preserve_each_subject(session_search, statement, query):
    hits, = session_search("Measure both", statement, query)
    assert "12 ms" in _preview(hits)


def test_confirmed_people_are_not_inferred_from_trial_counts_or_a_target(session_search):
    unavailable, measured = session_search(
        "점검 결과 정리",
        "Falcon 전환은 27건을 검증했습니다. 목표 인원은 Falcon 50명입니다.\n"
        "Merlin 사용자 17명이 전환을 마쳤습니다.",
        "Falcon 전환은 몇 명에게 적용했어?", "Merlin 전환은 몇 명이 마쳤어?",
    )
    assert not unavailable and "17명" in _preview(measured)


def test_multiple_settings_retain_polarity_when_the_first_line_only_names_them(session_search):
    hits, = session_search(
        "설정 점검",
        "자동 재시작과 자동 알림 설정입니다.\n"
        "| 항목 | 상태 |\n|---|---|\n| 재시작 | 비활성 |\n| 자동 알림 | 활성 |\n| 인쇄 | 보류 |",
        "자동 재시작과 자동 알림은 켜뒀어?",
    )
    assert hits and "비활성" in hits[0].snippet and "알림 | 활성" in hits[0].snippet


def test_unconfirmed_value_in_question_is_not_evidence(session_search):
    hits, = session_search(
        "Was the Lumen desktop p95 latency 83 ms?",
        "The measurement run ended before Lumen desktop p95 latency could be recorded.",
        "What was the Lumen desktop p95 latency in ms?",
    )

    assert "83 ms" not in _preview(hits)


def test_guessed_request_title_does_not_contradict_a_terse_verified_answer(session_search):
    hits, = session_search(
        "Was the Lumen desktop p95 latency 83 ms?",
        "Measured 47 ms.",
        "What was the Lumen desktop p95 latency in ms?",
    )
    assert "47 ms" in _preview(hits) and "83 ms" not in _preview(hits)


def test_excluded_runtime_is_not_a_request_to_compare(session_search):
    english, korean = session_search(
        "Measure both clients",
        "Lumen desktop p95 latency 61 ms. Lumen CLI p95 latency 27 ms.",
        "What is Lumen desktop p95 latency in ms, not the CLI?",
        "Lumen CLI 말고 desktop p95 지연 몇 ms?",
    )
    for hits in (english, korean):
        assert "61 ms" in _preview(hits) and "27 ms" not in _preview(hits)


def test_percentile_label_is_not_itself_a_measurement(session_search):
    hits, = session_search(
        "Collect timings.",
        "Lumen p95 ms column is empty.",
        "What is the Lumen p95 latency in ms?",
    )
    assert not hits


def test_goal_is_not_an_observation_but_remains_searchable(session_search):
    measured, target = session_search(
        "Lumen desktop latency review",
        "The Lumen desktop p95 goal is 50 ms. No measurement yet.",
        "What is the measured Lumen desktop p95 in ms?",
        "What is the Lumen desktop p95 goal in ms?",
    )
    assert "50 ms" not in _preview(measured)
    assert "50 ms" in _preview(target)


def test_one_statement_with_an_explicit_update_preserves_history(session_search):
    current, original, history = session_search(
        "Lumen CLI latency",
        "Lumen CLI p95 was 14 ms before batching and is now 22 ms.",
        "Current Lumen CLI p95 in ms?",
        "Original Lumen CLI p95 in ms?",
        "Compare previous and current Lumen CLI p95 in ms.",
    )
    assert "22 ms" in _preview(current) and "14 ms" not in _preview(current)
    assert "14 ms" in _preview(original) and "22 ms" not in _preview(original)
    assert "14 ms" in _preview(history) and "22 ms" in _preview(history)


def test_same_interface_does_not_combine_two_products(session_search):
    hits, = session_search(
        "Compare products",
        "Lumen CLI p95 28 ms, Orion CLI p95 61 ms.",
        "What was the Lumen CLI p95 in ms?",
    )
    assert "28 ms" in _preview(hits) and "61 ms" not in _preview(hits)


def test_request_supplies_only_missing_scope_axis(session_search):
    production, staging = session_search(
        "Record the Lumen production CLI latency in ms.",
        "Lumen CLI latency was 27 ms. In staging, Lumen CLI latency was 81 ms.",
        "What was the Lumen production CLI latency in ms?",
        "What was the Lumen staging CLI latency in ms?",
    )

    assert "27 ms" in _preview(production) and "81 ms" not in _preview(production)
    assert "81 ms" in _preview(staging) and "27 ms" not in _preview(staging)


def test_comparison_keeps_both_interface_values_in_same_preview(session_search):
    comparison, cli = session_search(
        "Compare Lumen log flush p95 across the CLI and desktop.",
        "Lumen CLI log flush p95 was 27 ms, while Lumen desktop log flush p95 was 61 ms.",
        "Compare Lumen log flush p95 in ms for CLI and desktop.",
        "What is the Lumen CLI log flush p95 in ms?",
    )

    assert any(all(value in hit.snippet for value in ("27 ms", "61 ms")) for hit in comparison)
    assert "27 ms" in _preview(cli) and "61 ms" not in _preview(cli)


def test_other_percentile_does_not_supply_a_missing_value(session_search):
    p99, p95 = session_search(
        "Record Lumen latency percentiles.",
        "Lumen p99 latency was 23 ms and Lumen p95 latency was not measured.",
        "What was Lumen p99 latency in ms?",
        "What was Lumen p95 latency in ms?",
    )

    assert "23 ms" in _preview(p99)
    assert "23 ms" not in _preview(p95)


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_wiki_heading_qualifies_the_measurement_below_it(tmp_path, backend):
    wiki = tmp_path / "wiki"
    page = wiki / "20 지식" / "lumen.md"
    page.parent.mkdir(parents=True)
    page.write_text(
        "# Lumen measurements\n\n## Desktop\n\nLumen p95 latency was 61 ms.\n\n"
        "## CLI\n\nLumen p95 latency was 27 ms.\n",
        encoding="utf-8",
    )
    if backend == "hybrid":
        if not fts5_trigram_available():
            pytest.skip("SQLite FTS5 trigram required for hybrid search")
        assert rebuild_search_index(tmp_path, wiki).documents == 1

    for interface, expected, other in (("desktop", "61 ms", "27 ms"), ("CLI", "27 ms", "61 ms")):
        hits = search_knowledge(f"What was Lumen {interface} p95 latency in ms?",
                                project_root=tmp_path, wiki_root=wiki, backend=backend)
        assert expected in _preview(hits) and other not in _preview(hits)
