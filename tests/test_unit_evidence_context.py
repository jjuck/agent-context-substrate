"""Keep unit expressions and Korean deployment cues local to their evidence."""

from __future__ import annotations

import json

import pytest

from agent_context_substrate.conversation_index import _REPEATED_POSITION
from agent_context_substrate.evidence_scope import EvidenceScope, measurement_mask, qualifiers
from agent_context_substrate.finalize_artifacts import FinalizeArtifactOptions, build_finalize_artifacts
from agent_context_substrate.ledger import SessionLedger
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.search_index import fts5_trigram_available
from agent_context_substrate.session_bundle import SessionBundle, SessionMessage
from agent_context_substrate.task_evidence import STATUS_BIT


@pytest.mark.parametrize(("question", "answer", "other"), [
    ("재봉기 가이드 간격은 몇 mm였지?", "간격은 2.4밀리미터입니다.", "간격은 4 cm입니다."),
    ("What was the coupler gap in millimetres?", "The coupler gap was 9㎜.", "The contact area was 9 mm²."),
    ("How many millimeters is the clearance?", "The clearance is 15 mm.", "The variance is 15 ms."),
    ("서랍 내부 폭은 몇 cm?", "폭은 18센티미터입니다.", "넓이는 18 cm^2입니다."),
    ("How many meters is the cable?", "The cable is 2.1 metres.", "The reels are 2.1 km apart."),
    ("경로 왕복 거리가 몇 킬로미터였지?", "왕복 12㎞입니다.", "중간 쉼터는 12미터 앞입니다."),
    ("휴식 기간을 몇 주로 정했어?", "휴식 기간을 세 주로 정했습니다.", "기념 행사는 3주년에 열립니다."),
    ("What is the retention period in weeks?", "The retention period is six weeks.", "The grace period is 6 days."),
    ("How many weeks is the retry interval?", "The retry interval is 2 weeks.", "The next step starts at 2 hours."),
    ("What is the retention period in days?", "The retention period is 8 days.", "The grace period is 8 weeks."),
    ("잔여 보온 시간은 몇 시간?", "보온은 두 시간 유지됩니다.", "활성화 시각은 7시입니다."),
    ("How many hours has the kiln run?", "The kiln ran four hours.", "The heater cycled five times."),
    ("직조 걸리는 데 몇 분?", "한 분 정도 걸립니다.", "대신 두 분이 참여했습니다."),
    ("참고 문서는 몇 줄이야?", "참고 문서는 열 줄입니다.", "참고 문서는 10개입니다."),
    ("백업 목록에 몇 행이 있었어?", "목록에 13행이 있습니다.", "검증 항목은 13건입니다."),
    ("How many lines are in the roster?", "The roster has four lines.", "The audit triggered 4 events."),
])
def test_explicit_measurement_excludes_other_units(question, answer, other):
    scope = EvidenceScope.parse(question)

    assert scope.unit and scope.unit.search(answer)
    assert scope.unit_bit & measurement_mask(answer)
    assert not scope.unit_bit & measurement_mask(other)
    assert scope.focus(other) == ""
    assert scope.focus(f"{other}\n{answer}") == answer.rstrip(".")


def test_line_count_uses_a_measurement_bit_below_other_index_signals():
    unit_bit = EvidenceScope.parse("삭제 기록이 몇 줄?").unit_bit

    assert 0 < unit_bit < _REPEATED_POSITION < STATUS_BIT
    assert measurement_mask("삭제 기록은 5줄입니다.") & unit_bit == unit_bit


@pytest.mark.parametrize(("question", "observed", "other"), [
    ("지난 회수 물품이 최종 몇 건이었어?", "회수 물품은 총 8건입니다.",
     "이어서 할 일은 반납함에 회수 물품 24건을 넣는 일입니다."),
    ("안내 파일에 실제로 몇 줄 남았어?", "안내 파일에 17줄이 남았습니다.",
     "제목은 1줄로 세어 본문 시작 위치를 자동으로 계산합니다."),
    ("최종 누락 보고가 몇 건이었어?", "누락 보고는 7건입니다.",
     "처리 한도는 20건입니다."),
    ("How many actual records were recorded?", "The inspection recorded 12 records.",
     "We plan to import 37 records for the next inspection."),
    ("작업표에서 최종 재작업이 몇 건이었어?", "작업표를 보면 재작업은 7건으로 확인됩니다.",
     "재작업에 해당하는 테스트 주문 4건을 넣으면 됩니다."),
    ("저장 작업이 실제 로그에 몇 줄 남겼어?", "저장 완료 후 로그에 9줄을 남겼습니다.",
     "저장에 성공하면 로그에 확인 메시지 1줄을 씁니다."),
])
def test_observed_count_does_not_use_a_plan_setting_or_counting_rule(question, observed, other):
    scope = EvidenceScope.parse(question)

    assert scope.focus(other) == ""
    assert scope.focus(f"{other}\n{observed}") == observed.rstrip(".")


@pytest.mark.parametrize(("question", "answer"), [
    ("다음 회수 훈련은 어떤 보관함으로 몇 건 구성하기로 했지?",
     "이어서 할 일은 동쪽 보관함에 24건을 넣는 일입니다."),
    ("안내문은 제목까지 포함해서 최종 몇 줄로 만들기로 했지?", "안내문은 12줄로 만들기로 했습니다."),
    ("저장 성공 시 확인 메시지를 몇 줄 남겨?", "저장에 성공하면 로그에 확인 메시지 1줄을 씁니다."),
    ("요약은 최종 몇 줄 읽어야 해?", "맨 위 4줄을 읽으면 됩니다."),
    ("최종 이용 목표는 몇 건이었어?", "목표는 20건입니다."),
    ("최종 참여자가 몇 명이었어?", "토론 참가자는 12명입니다."),
    ("첫 데이터 행은 몇 번으로 세지?", "헤더를 포함해서 첫 데이터 행은 2입니다."),
    ("오류가 있으면 몇 행부터 다시 읽어?", "5행부터 다시 읽습니다."),
])
def test_other_intents_can_recall_plans_goals_and_row_identifiers(question, answer):
    assert EvidenceScope.parse(question).focus(answer).rstrip(".") == answer.rstrip(".")


@pytest.mark.parametrize("text", [
    "운영실로 보냅니다.",
    "운영 지원실에서 처리합니다.",
    "운영 데스크에 인계했습니다.",
    "운영 장애표에 기록합니다.",
    "운영 화면으로 돌아가세요.",
    "운영 승인을 받았습니다.",
    "운영 계약을 갱신합니다.",
    "운영 시간표를 올렸습니다.",
    "운영 담당자에게 보고합니다.",
    "스테이징 안내 문서를 운영실에 공유했습니다.",
    "스테이징과 운영 승인 절차를 검토합니다.",
    "식당 운영 지연됐다는 안내가 왔습니다.",
    "운영계획을 검토합니다.",
    "실험 서버를 시범 운영 중입니다.",
    "운영체제에서 전원을 제어합니다.",
])
def test_ordinary_operations_are_not_a_deployment_tier(text):
    assert "production" not in qualifiers(text)


@pytest.mark.parametrize("text", [
    "운영 환경에 반영했습니다.",
    "운영 서버에서 재현했습니다.",
    "운영계에서 반영했습니다.",
    "운영에서만 나타납니다.",
    "운영에서는 14초 걸립니다.",
    "운영 배포 직전입니다.",
    "운영 값으로 사용합니다.",
    "운영 타임아웃은 18초입니다.",
    "운영 p95 지연을 다시 측정합니다.",
    "production calibration ran during the day.",
])
def test_explicit_production_context_remains_a_qualifier(text):
    assert "production" in qualifiers(text)


@pytest.mark.parametrize(("question", "subject", "value", "other"), [
    ("운영 지연은 몇 ms야?", "지연", "23 ms", "40 ms"),
    ("운영 재시도는 몇 회야?", "재시도", "2회", "4회"),
    ("운영 성공률은 몇 %였어?", "성공률", "98%", "89%"),
    ("운영 기준 몇 초야?", "기준", "11초", "33초"),
    ("운영 CLI에서 몇 초였지?", "CLI 연결 대기", "3초", "9초"),
    ("운영 명령줄 연결 대기는 몇 초?", "명령줄 연결 대기", "3초", "8초"),
    ("운영 로그 보존은 몇 주?", "로그 보존", "6주", "2주"),
    ("운영 지표의 실패율은 몇 %?", "지표 실패율", "3%", "9%"),
    ("운영 처리량은 초당 몇 건?", "처리량", "초당 20건", "초당 14건"),
])
def test_production_readings_cannot_inherit_a_staging_value(question, subject, value, other):
    scope = EvidenceScope.parse(question)
    answer = f"운영 {subject}: {value}"
    staging = f"스테이징 {subject}: {other}"

    assert "production" in scope.requested
    assert scope.focus(staging) == ""
    assert scope.focus(answer) == answer


@pytest.mark.parametrize("question", [
    "운영과 스테이징의 지연 차이는 몇 초야?",
    "운영/스테이징 응답시간은 몇 초야?",
    "스테이징과 운영의 반응 시간 차이는 몇 초야?",
    "staging과 운영의 지연 차이 몇 초인지 알려줘",
])
def test_a_bare_korean_tier_is_recognized_in_a_comparison(question):
    scope = EvidenceScope.parse(question)
    answer = "운영 지연은 12초입니다. 스테이징 지연은 23초입니다. 테스트 환경 지연은 47초입니다."

    assert scope.requested == {"production", "staging"}
    assert scope.comparing
    assert set(scope.focus(answer).splitlines()) == {"운영 지연은 12초입니다", "스테이징 지연은 23초입니다"}


@pytest.mark.parametrize(("question", "expected_tier"), [
    ("운영 말고 스테이징에서는 몇 초야?", "staging"),
    ("스테이징 말고 운영에서는 몇 초야?", "production"),
    ("스테이징 말고 운영 몇 초야?", "production"),
])
def test_a_bare_korean_tier_respects_exclusion(question, expected_tier):
    assert EvidenceScope.parse(question).requested == {expected_tier}


def test_minutes_are_recalled_when_an_operations_office_is_the_recipient():
    scope = EvidenceScope.parse("온실 환기 종료 후 몇 분 지나면 운영실로 알리나요?")
    answer = "온실 환기 종료 7분 뒤에 담당자에게 알립니다."

    assert not scope.requested
    assert scope.focus(answer) == answer.rstrip(".")


def test_distinct_measurement_questions_keep_both_requested_units():
    scope = EvidenceScope.parse("온실 차광망 길이는 몇 m이고 폭은 몇 cm야?")
    answer = "길이는 1.4 m입니다. 폭은 80 cm입니다. 설치 인원은 네 명입니다."

    assert set(scope.focus(answer).splitlines()) == {"길이는 1.4 m입니다", "폭은 80 cm입니다"}


@pytest.mark.parametrize(("question", "statement", "other_scope"), [
    ("운영 환경에서 재보니 모루 틈은 몇 mm?",
     "운영 환경 모루 틈은 6 mm로 미확정입니다, 스테이징 모루 틈은 8 mm입니다.", "8 mm"),
    ("What was the production lamp runtime in hours?",
     "The production lamp runtime is unverified at 7 hours, but the staging runtime was 5 hours.", "5 hours"),
])
def test_uncertainty_cannot_supply_a_number_in_the_requested_tier(question, statement, other_scope):
    scope = EvidenceScope.parse(question)

    assert scope.focus(statement) == ""
    staging = EvidenceScope.parse(question.replace("운영 환경", "스테이징").replace("production", "staging"))
    assert other_scope in staging.focus(statement)


@pytest.mark.parametrize("mode", ["knowledge", "conversation"])
def test_units_constrain_recall_in_both_search_modes(tmp_path, mode):
    if mode == "conversation" and not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required for conversation search")

    paths = HarnessPaths(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    paths.ensure_project_dirs()
    session = SessionBundle("shelf", [
        SessionMessage(1, "user", "Measure Juniper shelf depth."),
        SessionMessage(2, "assistant", "Juniper shelf depth is 13 millimetres. Juniper installation took 35 minutes."),
        SessionMessage(3, "user", "배양기 저온 점검 주기를 기록해줘."),
        SessionMessage(4, "assistant", "배양기 저온 점검 주기는 6주입니다. 배양기 첫 검사일은 18일입니다."),
        SessionMessage(5, "user", "운송장 대조표 길이를 최종 확인해줘."),
        SessionMessage(6, "assistant", "운송장 대조표는 8줄입니다. 머리글은 한 줄로 세도록 했습니다."),
    ], source="codex", title="Juniper shelf and cabinet inspection")
    raw = paths.exports_dir / "raw" / "shelf.json"
    raw.parent.mkdir(parents=True)
    raw.write_text(json.dumps(session.to_raw_bundle(), ensure_ascii=False), encoding="utf-8")
    build_finalize_artifacts(
        session_bundle=session, raw_export_path=raw, paths=paths,
        options=FinalizeArtifactOptions(session_id="shelf", packet_id="shelf", macro_context="equipment measurements"),
    )
    SessionLedger(paths.index_dir / "session_ledger.json").mark_completed(
        session_id="shelf", pipeline="session_finalize", artifact_paths={"raw_export_path": str(raw)},
    )

    for question, expected, wrong in [
        ("What was Juniper shelf depth in mm?", "13 millimetres", "35 minutes"),
        ("What was Juniper shelf depth in cm?", "", "13 millimetres"),
        ("배양기 저온 점검 주기는 몇 주였지?", "6주", "18일"),
        ("배양기 저온 점검 주기는 몇 시간이야?", "", "18일"),
        ("운송장 대조표는 최종 몇 줄이었어?", "8줄", "머리글"),
    ]:
        hits = search_knowledge(
            question, project_root=paths.project_root, wiki_root=paths.wiki_root, mode=mode, backend="lexical",
        )
        if expected:
            preview = "\n".join(hit.snippet for hit in hits)
            assert expected in preview and wrong not in preview
        else:
            assert not hits
