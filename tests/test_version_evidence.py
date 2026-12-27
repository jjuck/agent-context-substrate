from pathlib import Path
import runpy

import pytest

from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.search_index import fts5_trigram_available, rebuild_search_index
from agent_context_substrate.task_evidence import TaskEvidence


EN_BUILD = "What firmware build is installed on the optical reader?"
KO_VERSION = "압력 단말에 설치된 펌웨어 버전이 뭐야?"


@pytest.mark.parametrize(("query", "text"), [
    (EN_BUILD, "The optical reader's firmware build number is R-918."),
    (EN_BUILD, "The optical reader reports firmware build no. R-847."),
    (EN_BUILD, "The optical reader firmware build was not recorded."),
    (EN_BUILD, "No firmware build was recorded for the optical reader."),
    (KO_VERSION, "압력 단말 펌웨어 버전은 v3.4.5입니다."),
    (KO_VERSION, "압력 단말 펌웨어 버전은 확인할 수 없습니다."),
    ("What software version is installed for the analysis tool?", "The analysis tool software version is 2.8."),
    ("What is the build number of the inspection client?", "The inspection client build number is Q-217."),
    ("수집기 소프트웨어 빌드 번호 확인해 줘.", "수집기 소프트웨어 빌드 번호는 N-631입니다."),
])
def test_explicit_version_values_and_unavailable_reports_survive(query, text):
    task = TaskEvidence.parse(query, None)
    assert task.version is not None
    assert task.version_evidence(text) == text
    assert task.supported_field(text, "")


@pytest.mark.parametrize(("query", "text"), [
    (EN_BUILD, "The optical reader returned 4 matches for the calibration tag."),
    (EN_BUILD, "The optical reader firmware build failed because the device was disconnected."),
    (EN_BUILD, "The optical reader uses firmware version 3.5.7."),
    (EN_BUILD, "The optical reader software build is A-648."),
    (EN_BUILD, "The optical reader firmware build is planned to be R-256."),
    (EN_BUILD, "The optical reader firmware build R-256 failed to install."),
    (EN_BUILD, "The optical reader firmware build was checked, but the wireless result was not recorded."),
    (EN_BUILD, "The optical reader read the tag. The spare printer firmware build is P-167."),
    (KO_VERSION, "압력 단말은 시험 태그를 2.6초 안에 읽었습니다."),
    (KO_VERSION, "압력 단말 펌웨어 버전은 2.6.7로 설치되지 않았습니다."),
    ("What software version runs on the terminal?", "The terminal firmware version is 2.6.7."),
])
def test_device_behavior_sibling_values_and_unconfirmed_builds_are_not_evidence(query, text):
    task = TaskEvidence.parse(query, None)
    assert task.version is not None
    assert not task.version_evidence(text)
    assert not task.supported_field(text, "")


@pytest.mark.parametrize(("query", "text"), [
    ("How do I check the installed firmware version?", "Open the diagnostic page and choose System."),
    ("Why did we change the firmware build?", "Reading damaged calibration tags was unreliable."),
    ("What changed in the firmware build?", "The new scanner reports expired calibration tags."),
    ("펌웨어 버전을 어떻게 확인해?", "진단 메뉴에서 시스템 탭을 열면 됩니다."),
    ("프로그램 빌드를 바꾼 이유가 뭐야?", "오래된 드라이버가 지원되지 않았습니다."),
    ("What build materials are used for the mounting bracket?", "We use stainless steel."),
    ("What do I need to build the application?", "Install the compiler before running the build."),
    ("원본을 바꾼 뒤 재생 링크는 어떤 영상 버전이 나와?", "복사본에 고정되어 원래 영상이 재생됩니다."),
    ("소프트웨어 버전의 기본 노출값이 몇 ms인지 확인해 줘.", "기본 노출값은 12 ms입니다."),
    ("What timeout does software version 4.2 use?", "The timeout is 12 seconds."),
    ("자동 변환 조건과 캐시가 몇 버전부터 바뀌는지 알려줘.", "캐시 v4부터 변환하며 주석을 먼저 제외합니다."),
])
def test_procedural_and_explanatory_version_questions_are_unchanged(query, text):
    assert TaskEvidence.parse(query, None).version_evidence(text) == text


def test_short_reply_needs_its_own_matching_version_question():
    task = TaskEvidence.parse(EN_BUILD, None)
    assert task.version_evidence("R-861.", EN_BUILD) == "R-861."
    assert task.version_evidence("Could not verify.", EN_BUILD) == "Could not verify."
    assert not task.version_evidence("R-861.", "How does the optical reader respond to a calibration tag?")
    assert not task.version_evidence("The result was recorded in 2 seconds.", EN_BUILD)
    assert not task.version_evidence("Software build A-173.", EN_BUILD)


@pytest.fixture
def finalized(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "evaluate_independent_recall.py"
    finalize_sessions = runpy.run_path(str(script))["finalize_sessions"]
    sessions = [
        ("reader-behavior", "How does the desk reader respond to the calibration tag?",
         "The desk reader pulses twice when it reads the calibration tag."),
        ("optical-build", EN_BUILD, "The optical reader's firmware build number is R-918."),
        ("pressure-version", KO_VERSION, "압력 단말 펌웨어 버전은 확인할 수 없습니다."),
    ]
    roots, _ = finalize_sessions([
        {"id": key, "workspace": key, "at": "2025-01-03T12:00:00+00:00", "title": request,
         "turns": [[request, answer]]}
        for key, request, answer in sessions
    ], tmp_path)
    if fts5_trigram_available():
        rebuild_search_index(**roots)
    return roots


@pytest.mark.parametrize("route", ["lexical", "hybrid", "conversation"])
def test_search_requires_version_evidence_instead_of_a_behavior_match(finalized, route):
    if route != "lexical" and not fts5_trigram_available():
        pytest.skip("requires SQLite FTS5 with trigram")
    config = {"mode": route} if route == "conversation" else {"backend": route}

    def search(query):
        return search_knowledge(query, **finalized, **config)

    assert not search("What firmware build is installed on the desk reader that reads the calibration tag?")
    assert any("r-918" in hit.snippet.casefold() for hit in search(EN_BUILD))
    assert any("확인할 수 없" in hit.snippet for hit in search(KO_VERSION))


LINUX_BUILD = "검수 기록에 리눅스에서 사용한 OS 빌드 번호를 적어야 해. 어느 빌드였어?"
LINUX_REQUEST = "Who tested Linux and what build of the operating system did they use?"
LINUX_NOT_TESTED = "We have not run the Linux acceptance test yet."


@pytest.mark.parametrize("missing", [
    "we don't have an OS build number.",
    "운영체제 빌드 번호는 확인할 수 없습니다.",
])
def test_mixed_language_no_test_and_missing_os_build_preserve_only_the_relevant_clauses(missing):
    task = TaskEvidence.parse(LINUX_BUILD, None)
    answer = f"{LINUX_NOT_TESTED} The laptop is with the lab. I logged asset tag LT-802 but {missing}"
    evidence = task.version_evidence(answer, LINUX_REQUEST)
    assert evidence == f"{LINUX_NOT_TESTED}\n{missing}"
    assert task.version_evidence(evidence, LINUX_REQUEST) == evidence


@pytest.mark.parametrize("answer", [
    f"{LINUX_NOT_TESTED} The Windows OS build is W-928.",
    f"{LINUX_NOT_TESTED} The application build is A-432.",
    f"{LINUX_NOT_TESTED} The asset tag is AB-672.",
    f"{LINUX_NOT_TESTED} The Android test is complete. We do not have an OS build number.",
    f"{LINUX_NOT_TESTED} We copied the asset tag to the checkout sheet.",
    f"{LINUX_NOT_TESTED} We don't have an OS build number for the backup machine.",
    "The Linux backup laptop has not been tested. We do not have an OS build number.",
    "Nobody tested Linux for this example. We do not have an OS build number.",
])
def test_a_sibling_value_or_test_status_alone_cannot_supply_a_missing_os_build(answer):
    task = TaskEvidence.parse(LINUX_BUILD, None)
    assert task.version_evidence(answer, LINUX_REQUEST) == ""


def test_a_confirmed_os_value_takes_priority_over_an_earlier_missing_report_in_the_same_answer():
    task = TaskEvidence.parse("What OS build was tested on Linux?", None)
    confirmed = "The tested Linux OS build is L-480."
    answer = f"{LINUX_NOT_TESTED} We do not have an OS build number. Correction. {confirmed}"
    assert task.version_evidence(answer, LINUX_REQUEST) == confirmed


def test_number_from_an_app_build_for_the_requested_platform_is_not_an_os_version():
    task = TaskEvidence.parse("What OS build was tested on Linux?", None)
    assert not task.version_evidence("The display tool build for Linux is A-129.", LINUX_REQUEST)


def test_explicitly_different_device_cannot_inherit_the_requested_os_scope():
    query = "What OS build was tested on laptop A running Linux?"
    request = "What OS build was tested on laptop A running Linux?"
    answer = "The Linux test on laptop B has not been run. We do not have its OS build number."
    assert not TaskEvidence.parse(query, None).version_evidence(answer, request)


def test_platform_specific_unavailability_can_stand_on_its_own():
    task = TaskEvidence.parse(LINUX_BUILD, None)
    answer = "The Linux OS build number was not recorded."
    assert task.version_evidence(answer) == answer


def test_a_named_device_in_the_paired_request_cannot_be_replaced_by_another_device():
    task = TaskEvidence.parse("What OS build was tested on Linux?", None)
    request = "What OS build was tested on Linux on laptop A?"
    answer = "Laptop B Linux OS build number was not recorded."
    assert not task.version_evidence(answer, request)
