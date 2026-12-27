import pytest

from agent_context_substrate.observed_step import confirmed_step, reports_step_failure, step_outcome


@pytest.mark.parametrize("text,subject", [
    ("실제 앱의 Codex 훅 Stop 수집에 성공했습니다.", "실제 앱의 Codex 훅 Stop 수집"),
    ("큐 등록과 복구 파일 생성까지 확인했습니다.", "큐 등록과 복구 파일 생성"),
    ("임시 큐 등록에 성공했습니다.", "임시 큐 등록"),
    ("임시 큐 등록은 성공했습니다.", "임시 큐 등록"),
    ("복구 파일 생성을 확인했습니다.", "복구 파일 생성"),
    ("시작 화면 표시에 성공했습니다.", "시작 화면 표시"),
    ("표면 스캔에서 프로필 생성이 확인됐습니다.", "표면 스캔에서 프로필 생성"),
    ("The live app export succeeded.", "The live app export"),
    ("I confirmed the export.", "the export"),
    ("I confirmed that the export succeeded.", "the export"),
    ("The trial export succeeded in staging.", "The trial export in staging"),
])
def test_confirmed_step_keeps_the_narrow_reported_subject(text, subject):
    assert confirmed_step(text) == subject


@pytest.mark.parametrize("text", [
    '"The live app export succeeded."',
    "> 임시 큐 등록에 성공했습니다.",
    "예시로 실제 앱 수집에 성공했습니다.",
    "Expected result: The live app export succeeded.",
    "Suppose the live app export succeeded.",
    "The live app export apparently succeeded.",
    "If the live app export succeeds, I will confirm the file.",
    "The live app export succeeded in staging although the run was incomplete.",
    "I confirmed the export then. I compared the file in another task as well.",
    "I confirmed the export is pending.",
    "I couldn't confirm the live app export.",
    "The export succeeded? Please check again.",
    "The queue test failed.",
    "It succeeded.",
    "확인했습니다.",
    "실제 앱 Stop 수집에 실패했습니다.",
    "운영 서버를 켜면 Osprey 업로드에 성공했습니다.",
    "가설대로 진행할 경우 Osprey 업로드에 성공했습니다.",
    "업로드가 실패한 것을 확인했습니다.",
    "큐 등록 성공 가능성을 확인했습니다.",
    "복구 파일이 생성됐는지 확인했습니다.",
    "복구 파일이 미생성임을 확인했습니다.",
    "수집에 성공했다는 예시 로그를 확인했습니다.",
])
def test_nonconfirmation_does_not_supply_a_reported_subject(text):
    assert confirmed_step(text) == ""


@pytest.mark.parametrize("text,expected", [
    ("업로드가 실패한 것을 확인했습니다.", True),
    ("운영 서버를 켜면 업로드가 실패한 것을 확인했습니다.", False),
    ('"The export failed."', False),
    ("The export has not failed.", False),
    ("The export had failed but now works.", False),
    ("The export had failed but recovery is still pending.", True),
    ("업로드가 실패한 것이 아닙니다.", False),
    ("업로드가 실패했지만 이제는 정상 동작합니다.", False),
])
def test_failure_must_be_asserted_and_remains_distinct_from_success(text, expected):
    assert reports_step_failure(text) is expected
    assert confirmed_step(text) == ""


@pytest.mark.parametrize("text,outcome", [
    ("운영 앱 내보내기에 성공했습니다.", ("운영 앱 내보내기", "success")),
    ("운영 앱 내보내기가 실패했습니다.", ("운영 앱 내보내기", "failure")),
    ("The export succeeded in staging.", ("The export in staging", "success")),
    ("The export failed in staging.", ("The export in staging", "failure")),
    ("I confirmed the export.", None),
    ("I confirmed that the export succeeded.", None),
    ("The export failed, but the retry succeeded.", None),
    ("If the network is blocked, the export failed.", None),
    ("The export did not fail.", None),
    ("업로드가 실패한 것이 아닙니다.", None),
    ("업로드가 실패한 것을 확인했습니다.", None),
])
def test_only_explicit_named_success_or_failure_is_a_step_outcome(text, outcome):
    assert step_outcome(text) == outcome
