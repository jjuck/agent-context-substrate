from types import SimpleNamespace

import pytest

from agent_context_substrate.retrieval_scoring import (
    make_snippet,
    opposing_periods,
    rank_hits,
    score_text,
    source_rank,
    temporal_preference,
    tokenize_query,
)


def test_tokenize_query_keeps_korean_words_and_drops_single_character_tokens():
    assert tokenize_query("A 그래프 retrieval.py b") == ["그래프", "retrieval.py"]


@pytest.mark.parametrize("topic", [
    "작업장 안전일지", "전주 물류센터 주문", "전월세 계약", "이번 주문", "금주 캠페인", "이번 주택 조사",
])
def test_korean_compounds_and_place_names_are_not_periods(topic):
    assert temporal_preference(topic) == 0
    assert not opposing_periods(topic, "오늘 이번 주 이번 달 접수")
    assert not opposing_periods(topic, "어제 지난주 지난달 접수")


@pytest.mark.parametrize(("past", "current"), [
    ("전일 대비", "금일 집계"), ("전주 실적", "이번 주에"), ("지난 주말", "금주 실적"),
    ("저번 주보다", "이번주"), ("전월 대비", "당월 실적"), ("지난달", "이달 초"),
])
def test_korean_relative_periods_still_exclude_the_other_period(past, current):
    assert temporal_preference(past) < 0
    assert opposing_periods(past, current)
    assert opposing_periods(current, past)


@pytest.mark.parametrize("question", [
    "이제 신청서에 어떤 코드를 기재해야 하나요? 예전 양식 코드로 적으면 안 돼요.",
    "현재 도면 기호는 무엇입니까? 이전 부품 번호를 사용하지 마세요.",
    "Which is the current rule? Don't reuse the previous instruction.",
])
def test_do_not_reuse_old_value_requests_only_the_current_value(question):
    assert temporal_preference(question) == 1


@pytest.mark.parametrize("question", [
    "현재 기준과 예전 기준을 비교해 줘. 이전 코드를 쓰면 안 됩니다.",
    "이전 양식은 언제부터 못 썼어? 지금 결정과의 차이가 궁금해.",
    "예전 코드를 적으면 안 되는 이유가 뭐였죠?",
    "Give me the current and previous versions. Do not use the previous one.",
])
def test_an_actual_comparison_or_a_past_question_still_preserves_history(question):
    assert temporal_preference(question) == -1


def test_score_text_weights_repeated_terms_and_all_terms_bonus():
    score = score_text("alpha alpha beta", ["alpha", "beta"])

    assert score == pytest.approx(4.25)


def test_make_snippet_centers_first_matching_term_and_compacts_whitespace():
    snippet = make_snippet("intro\n" + "x" * 20 + " target " + "y" * 20, ["target"], radius=8)

    assert snippet.startswith("...")
    assert snippet.endswith("...")
    assert "target" in snippet
    assert "\n" not in snippet


def test_rank_hits_orders_by_score_then_source_rank_title_and_hit_id():
    hits = [
        SimpleNamespace(source_type="raw_message", score=10.0, title="z", hit_id="3"),
        SimpleNamespace(source_type="wiki", score=10.0, title="b", hit_id="2"),
        SimpleNamespace(source_type="packet", score=11.0, title="a", hit_id="1"),
    ]

    ranked = rank_hits(hits)

    assert [hit.hit_id for hit in ranked] == ["1", "2", "3"]


def test_rank_hits_can_prioritize_recovery_source_order_before_score():
    hits = [
        SimpleNamespace(source_type="recovery_packet", score=99.0, title="packet", hit_id="2"),
        SimpleNamespace(source_type="recovery_brief", score=1.0, title="brief", hit_id="1"),
    ]

    ranked = rank_hits(hits, source_priority_first=True)

    assert [hit.hit_id for hit in ranked] == ["1", "2"]
    assert source_rank("unknown") == 99
