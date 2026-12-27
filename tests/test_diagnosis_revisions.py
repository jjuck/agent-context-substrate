from dataclasses import replace

import pytest

from agent_context_substrate.diagnosis_revisions import retracted_diagnoses
from agent_context_substrate.knowledge_relevance import KnowledgeQuery
from agent_context_substrate.task_evidence import Observation


QUERY = "What caused the upload startup pause after the replay?"
OLD = "Our first diagnosis was buffer eviction."
NEW = "The buffer eviction diagnosis was wrong. The replay confirmed queue lock contention."


def _pair(older=OLD, newer=NEW, *, old_request="", new_request=""):
    return [
        Observation(1, older, old_request or "Why does upload startup pause after login?", 1, "session-1", ""),
        Observation(2, newer, new_request or "Check the upload startup pause after replay.", 2, "session-2", ""),
    ]


def _retired(rows, query=QUERY, *, same_workspace=True):
    return retracted_diagnoses(rows, query, related=lambda *_: same_workspace)


@pytest.mark.parametrize("newer", [
    NEW,
    "The hypothesis of buffer eviction was disproven.",
    "We ruled out buffer eviction as the cause.",
    "Buffer eviction was not the root cause.",
])
def test_explicitly_named_english_diagnosis_is_retracted(newer):
    assert _retired(_pair(newer=newer)) == {1}


@pytest.mark.parametrize(("query", "older", "newer", "old_request", "new_request"), [
    (
        "서버 재시작 중 응답 지연의 최종 원인은 뭐였어?",
        "당초에는 응답 큐 역류를 원인으로 보고 있었습니다.",
        "기존 응답 큐 역류 가설은 폐기합니다. 실제 원인은 파일 잠금이었습니다.",
        "서버 재시작 중 응답 지연 원인이 뭐였어?",
        "서버 재시작 중 응답 지연을 다시 확인해 줘.",
    ),
    (
        "수신 시각 필드의 최종 선택이 뭐였어?",
        "수신 시각 필드에는 stream_received_at을 쓰면 됩니다.",
        "stream_received_at을 쓰라는 앞 메모는 철회합니다. 장치에서 보내는 값을 사용합니다.",
        "선택할 수신 시각 필드를 확인해 줘.",
        "수신 시각 필드를 다시 점검했어?",
    ),
    (
        "상자 번호 인덱스의 결정된 위치를 알려줘.",
        "임시 색인에서 PDF 5번째 페이지의 표지와 X7이 일치했습니다. 해당 전제로 검수했습니다.",
        "X7을 PDF 다섯 번째 페이지로 봤던 설명을 정정합니다. 표지 기호를 기준으로 찾았습니다.",
        "X7 상자 번호 인덱스 위치를 찾아줘.",
        "X7 상자 번호 인덱스 위치를 원본에서 확인해 줘.",
    ),
])
def test_korean_diagnosis_prior_note_and_ordinal_correction(query, older, newer, old_request, new_request):
    assert _retired(_pair(older, newer, old_request=old_request, new_request=new_request), query) == {1}


@pytest.mark.parametrize("newer", [
    "The buffer eviction diagnosis was not ruled out.",
    "If the buffer eviction diagnosis was wrong, we should check the startup lock.",
    "The buffer eviction diagnosis might be wrong.",
    "Example: The buffer eviction diagnosis was wrong.",
    "The buffer eviction diagnosis was wrong. This conclusion applies only to staging.",
    "The buffer eviction diagnosis was wrong. The correction was withdrawn.",
    "The buffer eviction diagnosis was wrong. The wording only was corrected.",
    "The buffer eviction diagnosis was wrong?",
    "The buffer eviction diagnosis was wrong to include in the report.",
    "The buffer eviction diagnosis was wrong for the secondary unit.",
    "The buffer exhaustion diagnosis was wrong.",
    "That diagnosis was wrong.",
])
def test_unconfirmed_rescinded_or_different_diagnosis_does_not_retract_prior(newer):
    assert not _retired(_pair(newer=newer))


@pytest.mark.parametrize(("earlier", "later"), [
    ("pump 1", "pump 2"),
    ("pump inlet", "pump outlet"),
    ("production", "staging"),
    ("Unit Atlas", "Unit Delta"),
])
def test_same_workspace_different_explicit_scope_does_not_retract_prior(earlier, later):
    rows = _pair(old_request=f"Check the upload startup pause on {earlier}.",
                 new_request=f"Check the upload startup pause on {later}.")
    assert not _retired(rows)


def test_shared_cause_words_without_an_incident_match_do_not_retract_prior():
    rows = _pair(
        newer="The buffer eviction diagnosis was wrong.",
        old_request="Why is export playback distorted near the endpoint?",
        new_request="What caused the upload startup pause?",
    )
    assert not _retired(rows)


def test_protect_history_other_workspaces_and_unknown_or_reversed_times():
    older, newer = _pair()
    assert not _retired([older, newer], "What was the original diagnosis at the time?")
    assert not _retired([older, newer], same_workspace=False)
    for stamp in (None, 0, 1):
        assert not _retired([older, replace(newer, stamp=stamp)])
    assert not _retired([replace(older, source=newer.source, order=5), replace(newer, order=3)])


def test_latest_affirmation_without_a_later_retraction_is_preserved():
    older, newer = _pair()
    subsequent = replace(older, index=3, stamp=3)
    assert _retired([older, newer, subsequent]) == {1}


def test_diagnosis_can_enable_comparison_without_a_setting_or_value_change():
    older, newer = _pair()
    rows = [replace(older, source="shared", order=2), replace(newer, source="shared", order=4)]
    assert KnowledgeQuery.parse(QUERY).superseded(rows) == {1}


def test_earlier_passage_containing_an_independent_diagnosis_is_preserved():
    older = OLD + " The export root cause was an inaccessible volume."
    assert not _retired(_pair(older=older))
