from __future__ import annotations

from dataclasses import replace

import pytest

from agent_context_substrate.task_evidence import Observation
from agent_context_substrate.value_revisions import may_replace_value, superseded_values


def _answer(index: int, body: str, *, request: str = "", original: str = "") -> Observation:
    return Observation(index, body, request, float(index), f"session-{index}", "", original=original)


def _retired(query: str, old: Observation, new: Observation, *, same_workspace: bool = True) -> set[int]:
    return superseded_values([old, new], query, related=lambda _old, _new: same_workspace)


@pytest.mark.parametrize(
    ("query", "older", "newer"),
    [
        (
            "What time does the west equipment gate open its side door?",
            "The west equipment gate opens its side door at 07:05 local time.",
            "The west equipment gate now opens its side door at 07:20 local time.",
        ),
        (
            "What is the current cover stock sample code?",
            "The cover stock sample code is N-21.",
            "The cover stock sample code changed to N-25.",
        ),
    ],
)
def test_confirmed_different_value_of_the_same_property_replaces_prior(query: str, older: str, newer: str) -> None:
    old, new = _answer(1, older), _answer(2, newer)
    assert may_replace_value(new)
    assert _retired(query, old, new) == {1}


def test_affirmative_percent_change_survives_focusing() -> None:
    query = "2층 검사대 벽 센서의 현재 습도 알림 기준은 몇 퍼센트예요?"
    old = _answer(1, "2층 검사대 벽 센서의 알림 기준은 64%입니다")
    new = _answer(
        2, "2층 검사대 벽 센서를 59%로 낮췄어요", request="2층 검사대 벽 센서 기준을 낮춰 주세요.",
        original="2층 검사대 벽 센서를 59%로 낮췄어요. 알림이 표시되는 조건은 그대로입니다.",
    )
    assert _retired(query, old, new) == {1}


@pytest.mark.parametrize("when", [None, 0.0, 1.0])
def test_missing_equal_and_reversed_clocks_do_not_create_a_revision(when: float | None) -> None:
    old = _answer(1, "The cover stock sample code is N-21.")
    new = replace(_answer(2, "The cover stock sample code changed to N-25."), stamp=when)
    assert not _retired("What is the current cover stock sample code?", old, new)


def test_same_subject_across_unrelated_workspaces_is_not_proof() -> None:
    old = _answer(1, "The cover stock sample code is N-21.")
    new = _answer(2, "The cover stock sample code changed to N-25.")
    assert not _retired("What is the current cover stock sample code?", old, new, same_workspace=False)


@pytest.mark.parametrize(
    "replacement",
    [
        "The north equipment gate now opens its side door at 07:20 local time.",
        "The west loading gate now opens its side door at 07:20 local time.",
        "The west equipment gate now opens its side door at 07:20 UTC.",
        "The west equipment gate now opens its side door at 07:20 CST.",
        "The west equipment gate now opens its side door at 07:20 local time only on Saturdays.",
        "In a simulated controller. The west equipment gate now opens its side door at 07:20 local time.",
        "The west equipment gate changed to open its side door at 07:20 local time. The change was rolled back.",
        "The west equipment gate might now open its side door at 07:20 local time.",
        "Example. The west equipment gate now opens its side door at 07:20 local time.",
    ],
)
def test_other_scope_or_unconfirmed_change_preserves_current_proof(replacement: str) -> None:
    old = _answer(1, "The west equipment gate opens its side door at 07:05 local time.")
    new = _answer(2, replacement)
    assert not _retired("What time does the west equipment gate open its side door?", old, new)


def test_scope_in_requests_identifies_primary_and_backup_devices() -> None:
    old = _answer(1, "The equipment gate opens its side door at 07:05 local time.", request="Check the backup unit.")
    new = _answer(2, "The equipment gate now opens its side door at 07:20 local time.", request="Check the primary unit.")
    assert not _retired("What time does the backup equipment gate open its side door?", old, new)


def test_summary_newline_does_not_lose_a_weekday_clock_restriction() -> None:
    old = _answer(1, "The north security gate opens the shared parking lane at 6:40 a.m.\non weekdays.")
    new = _answer(2, "The north gate now opens the weekday shared parking lane at 7:20 a.m.")
    query = "What time does the north security gate open the shared parking lane on weekdays?"
    assert _retired(query, old, new) == {1}
    assert not _retired(query, replace(old, body=old.body.replace("weekdays", "Saturdays")), new)


def test_scope_in_request_cannot_replace_production_with_simulation() -> None:
    old = _answer(1, "The west equipment gate opens its side door at 07:05 local time.")
    new = _answer(
        2, "The west equipment gate now opens its side door at 07:20 local time.",
        request="Check the simulation first.",
    )
    assert not _retired("What time does the west equipment gate open its side door?", old, new)


def test_incidental_identifier_cannot_hide_a_different_sample_report() -> None:
    old = _answer(1, "The cover stock sample code is N-21.")
    new = _answer(2, "The booklet stock sample code changed to N-25.")
    assert not _retired("What is the current cover stock sample code?", old, new)


def test_abbreviated_approval_can_be_bound_to_the_same_color_and_proof_materials() -> None:
    query = "미술관 겨울 전시 책자의 감청색 견본 번호가 뭐야?"
    old = _answer(
        1, "미술관 겨울 전시 소책자의 감청색 승인 기준은 B-12 색 견본입니다. 시안과 견본 상자에 번호를 넣었습니다.",
    )
    new = _answer(
        2, "미술관 담당자가 감청색을 B-29 견본으로 최종 승인했어요. 시안과 견본 상자의 번호를 교체했습니다.",
        request="기존 감청색은 사용하지 마세요. 다음 교정에 승인값을 반영해 줘.",
    )
    assert _retired(query, old, new) == {1}
    assert not _retired(query, old, replace(new, request="최종 승인값을 반영해 줘."))
    assert not _retired(query, old, replace(new, body=new.body.replace("시안과 ", "")))
    assert not _retired(query, old, replace(new, body=new.body.replace("감청색", "포스터의 감청색")))
    other = replace(old, index=0, body=old.body.replace("겨울 전시", "가을 전시").replace("B-12", "B-17"))
    assert not superseded_values([old, other, new], query, related=lambda _old, _new: True)
    assert not _retired(query, other, new)


def test_variant_approval_requires_independent_shared_references_and_an_explicit_withdrawal():
    query = "구청 겨울 행사 대여 장비의 저소음형 모델 번호는?"
    old = _answer(
        1, "구청 겨울 행사 대여 장비의 저소음형 모델은 RN-21입니다. 운영표와 출고 목록에 번호를 넣었습니다.",
    )
    new = _answer(
        2, "구청 담당자가 저소음형을 RN-29 모델로 최종 승인했습니다. 운영표와 목록의 번호를 교체했습니다.",
        request="기존 저소음형은 사용하지 마세요.",
    )
    assert _retired(query, old, new) == {1}
    assert not _retired(query, old, replace(new, request="기존 절전형은 사용하지 마세요."))
    assert not _retired(query, old, replace(new, body=new.body.replace("운영표와", "최종")))
    assert not _retired(query, old, replace(new, body=new.body.replace("구청", "시청")))
    assert not _retired(query.replace("겨울", "봄"), old, new)


def test_report_with_a_second_value_is_not_removed_wholesale() -> None:
    old = _answer(1, "The cover stock sample code is N-21. The binding stock sample code is M-7.")
    new = _answer(2, "The cover stock sample code changed to N-25.")
    assert not _retired("What is the current cover stock sample code?", old, new)


def test_only_the_original_prompt_of_a_retired_answer_is_removed() -> None:
    prompt = _answer(1, "Check the cover stock sample code.")
    prompt = replace(prompt, answer=False, order=3, request=prompt.body)
    old = replace(_answer(2, "The cover stock sample code is N-21."), source=prompt.source, order=4, request=prompt.body)
    new = _answer(3, "The cover stock sample code changed to N-25.")
    unrelated_repeat = replace(prompt, index=4, order=11)
    other_source = replace(prompt, index=5, source="other")
    assert superseded_values(
        [prompt, old, new, unrelated_repeat, other_source],
        "What is the current cover stock sample code?", related=lambda _old, _new: True,
    ) == {1, 2}


def test_an_identical_number_in_an_unrelated_clause_does_not_supply_a_change() -> None:
    old = _answer(1, "The cover stock sample code is N-21.")
    new = _answer(
        2, "The cover stock sample code is N-25.",
        original="The binding stock sample code was changed to N-25. The cover stock sample code is N-25.",
    )
    assert not _retired("What is the current cover stock sample code?", old, new)


def test_equal_time_spelling_is_not_a_replacement() -> None:
    old = _answer(1, "The west equipment gate opens its side door at 07:05 local time.")
    new = _answer(2, "The west equipment gate now opens its side door at 7:05 local time.")
    assert not _retired("What time does the west equipment gate open its side door?", old, new)


def test_a_historical_question_keeps_earlier_values() -> None:
    old = _answer(1, "The cover stock sample code is N-21.")
    new = _answer(2, "The cover stock sample code changed to N-25.")
    assert not _retired("What is the cover stock sample code history?", old, new)


@pytest.mark.parametrize(("query", "older", "newer"), [
    (
        "What time does rack 1's stock gate open the loading lane?",
        "Rack 1 stock gate opens the loading lane at 07:05 local time.",
        "Rack 2 stock gate now opens the loading lane at 07:20 local time.",
    ),
    (
        "1번 장비 자동 가습 알림 기준은 몇 퍼센트야?",
        "1번 장비 자동 가습 알림 기준은 60%입니다.",
        "2번 장비 자동 가습 알림 기준을 55%로 낮췄어요.",
    ),
])
def test_numbered_devices_in_the_evidence_are_distinct(query, older, newer):
    assert not _retired(query, _answer(1, older), _answer(2, newer))


@pytest.mark.parametrize(("context", "original_request"), [
    ("", "Only while the camera is offline, change the west gate opening time."),
    ("This change applies only while the camera is offline.", ""),
    ("I updated only the printed schedule. The controller is unchanged.", ""),
    ("This value takes effect next Monday.", ""),
    ("The new setting was not applied.", ""),
])
def test_current_value_survives_a_limited_update(context, original_request):
    query = "What time does the west equipment gate open its side door?"
    old = _answer(1, "The west equipment gate opens its side door at 07:05 local time.")
    body = "The west equipment gate now opens its side door at 07:20 local time."
    assert not _retired(query, old, _answer(2, body, request=original_request, original=f"{body} {context}"))


@pytest.mark.parametrize("failure", ["The audio check failed.", "Audio failed."])
def test_other_equipment_failure_does_not_invalidate_a_confirmed_replacement(failure):
    query = "What time does the west equipment gate open its side door?"
    old = _answer(1, "The west equipment gate opens its side door at 07:05 local time.")
    body = "The west equipment gate now opens its side door at 07:20 local time."
    assert _retired(query, old, _answer(2, body, original=f"{body} {failure}")) == {1}


def test_same_local_clock_in_twelve_and_twenty_four_hour_form_is_not_a_change():
    query = "What time does the west equipment gate open its side door?"
    old = _answer(1, "The west equipment gate opens its side door at 19:05 local time.")
    new = _answer(2, "The west equipment gate now opens its side door at 7:05 p.m. local time.")
    assert not _retired(query, old, new)


def test_explicit_from_to_change_names_the_old_value_without_hiding_a_different_schedule():
    query = "What is the current west equipment gate opening time?"
    old = _answer(1, "The west equipment gate opening time is 07:05 local time.")
    new = _answer(2, "The west equipment gate opening time changed from 07:05 to 07:20 local time.")
    assert _retired(query, old, new) == {1}
    assert not _retired(query, replace(old, body=old.body.replace("07:05", "06:55")), new)
    window = replace(new, body="The west equipment gate now opens its side door from 07:05 to 07:20 local time.")
    single_time = replace(old, body="The west equipment gate opens its side door at 07:05 local time.")
    assert not _retired("What time does the west equipment gate open its side door?", single_time, window)


def test_explicit_korean_before_after_threshold():
    query = "검사대 벽 센서의 현재 습도 알림 기준은 몇 퍼센트예요?"
    old = _answer(1, "검사대 벽 센서의 습도 알림 기준은 60%입니다.")
    new = _answer(2, "검사대 벽 센서의 습도 알림 기준을 60%에서 65%로 올렸어요.")
    assert _retired(query, old, new) == {1}


def test_a_differently_qualified_artifact_cannot_borrow_an_earlier_approval():
    query = "문화원 여름 축제 책자의 연회색 견본 번호가 뭐야?"
    old = _answer(
        1, "문화원 여름 축제 소책자의 연회색 승인 기준은 G-12 색 견본입니다. 시안과 견본 상자에 번호를 넣었습니다.",
    )
    new = _answer(
        2, "문화원 담당자가 연회색을 G-19 견본으로 최종 승인했어요. 시안과 견본 상자의 번호를 교체했습니다.",
        request="기존 연회색은 사용하지 마세요. 가을 축제 책자 교정에 승인값을 반영해 줘.",
    )
    assert not _retired(query, old, new)
