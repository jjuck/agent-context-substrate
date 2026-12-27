"""Project-name hints must never supply the missing assertion or authorization."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from agent_context_substrate.conversation_index import conversation_index_path, refresh_conversation_index
from agent_context_substrate.evidence_scope import EvidenceScope, measurement_mask, response_codes
from agent_context_substrate.finalize_artifacts import FinalizeArtifactOptions, build_finalize_artifacts
from agent_context_substrate.ledger import SessionLedger
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.search_index import fts5_trigram_available, rebuild_search_index
from agent_context_substrate.session_bundle import SessionBundle, SessionMessage
from agent_context_substrate.workspace_evidence import workspace_key, workspace_labels


@pytest.mark.parametrize("cwd", [None, 1, "/", "C:\\", r"C:Zephyr", "../Zephyr", "/tmp/../Zephyr",
                                 "/dev/src", "/tmp/workspace", "/tmp/q", r"C:\work\tests", "/tmp/2026"])
def test_no_match_for_generic_or_ambiguous_paths(cwd):
    assert not workspace_key(cwd)


@pytest.mark.parametrize(("cwd", "query", "label"), [
    (r"C:\not-public\Sun-Valley", "Which Sun Valley release is current?", "Sun Valley"),
    ("/not-public/Sun_Valley", "sun-valley에서 실패한 작업", "sun-valley"),
    ("/not-public/별마당", "별마당에서는 어떤 결정을 했어?", "별마당"),
    (r"C:\not-public\Zephyr", "Zephyr에서 진행한 결정", "Zephyr"),
])
def test_match_foreign_and_local_names_without_path_resolution(cwd, query, label):
    key = workspace_key(cwd)
    assert key and workspace_labels(query)[key] == label
    assert "not-public" not in key
    assert key not in workspace_labels("Which ZephyrNext or Sun-Valley-demo version works?")


def _finalize(root, sid, cwd, turns, day=5, *, clocks=None, ended_at=None, title="Follow up"):
    paths = HarnessPaths(project_root=root, wiki_root=root / "wiki")
    paths.ensure_project_dirs()
    messages = [
        SessionMessage(i + 1, "assistant" if i % 2 else "user", text,
                       {"timestamp": clocks[i] if clocks is not None else f"2026-03-{day:02d}T10:00:{i:02d}Z"})
        for i, text in enumerate(turns)
    ]
    bundle = SessionBundle(sid, messages, source="codex", title=title, metadata={"cwd": cwd},
                           started_at=f"2026-03-{day:02d}T09:00:00Z" if clocks is not None else None,
                           ended_at=ended_at)
    raw = paths.exports_dir / "raw" / f"{sid}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(json.dumps(bundle.to_raw_bundle()), encoding="utf-8")
    result = build_finalize_artifacts(
        session_bundle=bundle, raw_export_path=raw, paths=paths,
        options=FinalizeArtifactOptions(session_id=sid, packet_id=sid, macro_context="Follow up"),
    )
    SessionLedger(paths.index_dir / "session_ledger.json").mark_completed(
        session_id=sid, pipeline="session_finalize", artifact_paths={"raw_export_path": str(raw)},
    )
    return result.packet_json_path, raw


@pytest.fixture(params=["lexical", "hybrid", "conversation"])
def search(tmp_path, request):
    mode = request.param
    if mode != "lexical" and not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required")
    roots = {"project_root": tmp_path, "wiki_root": tmp_path / "wiki"}

    def run(query, **kwargs):
        if mode == "hybrid":
            rebuild_search_index(**roots)
        options = {"mode": "conversation"} if mode == "conversation" else {"backend": mode}
        hits = search_knowledge(query, **options, **roots, **kwargs)
        for hit in hits:
            detail = expand_hit(hit.hit_id, **roots, include_history=kwargs.get("include_history", False),
                                workspace=kwargs.get("workspace"))
            if kwargs.get("workspace"):
                with pytest.raises(ValueError):
                    expand_hit(hit.hit_id, **roots)
            rendered = json.dumps(detail.to_dict())
            assert "not-public" not in rendered and "workspace_key" not in rendered
            assert workspace_key("/not-public/Zephyr") not in rendered
        return " ".join(hit.snippet for hit in hits)

    return run


def _local_titles(tmp_path, cwd):
    for i, topic in enumerate(("인수 점검", "설치 순서")):
        _finalize(tmp_path, f"named-{i}", cwd, ["준비 상황", "승인 대기 중입니다."], title=f"별누리 {topic}")


def test_mixed_language_needs_a_single_confirmed_workspace_and_actual_answer(tmp_path, search):
    cwd = "C:/equipment/east/monitor"
    _local_titles(tmp_path, cwd)
    _finalize(tmp_path, "display", cwd, [
        "상태 경보가 울렸는데 해당 기록은 없어.", "경보 화면에서 누락된 행의 이벤트 이름은 GapReported입니다.",
        "다른 화면은?", "화면 점검 담당은 인사팀입니다.",
    ], title="마감 시각에 경보 행이 사라짐")
    _finalize(tmp_path, "neighbor", cwd, [
        "경보 화면에 어떤 기록이 없어?", "경보 화면에서 누락된 행은 OtherDisplay입니다.",
    ], title="다른제품 도구 경보 화면")
    _finalize(tmp_path, "next", cwd, [
        "소나무 서비스의 경보 화면도?", "누락된 행은 OtherService 경보 화면에 있습니다.",
        "다음 점검은?", "아카시아 프로그램의 경보 화면에는 OtherProgram 행이 없습니다.",
    ], title="경보 화면 점검 기록")
    question = "During the 별누리 incident what event name explained the missing row on the alarm screen?"
    text = search(question)
    assert "GapReported" in text
    assert "인사팀" not in text and "Other" not in text
    # The same first word in a different workspace removes the inference.
    _finalize(tmp_path, "ambiguous", "C:/equipment/west/monitor", ["작업", "확인 중"], title="별누리 진행 기록")
    assert "GapReported" not in search(question)
    # Explicit location disambiguates the otherwise identical title prefix.
    assert "GapReported" in search(question, workspace=cwd)
    assert "GapReported" not in search(question, workspace="C:/equipment/west/monitor")


def test_newer_same_named_checkout_cannot_exhaust_the_localized_shortlist(tmp_path, search):
    cwd = "C:/equipment/east/monitor"
    _local_titles(tmp_path, cwd)
    _finalize(tmp_path, "device", cwd, [
        "장비 재시작 후 상황 알려줘.", "경보 화면에서 행이 사라진 원인은 InvalidPayload입니다.",
    ], title="경보 화면 확인", day=4)
    # More unrelated rows than the bounded conversation shortlist can hold.
    for day in (6, 7, 8):
        turns = []
        for i in range(25):
            turns.extend(["서비스 점검", f"경보 화면에서 행이 빠진 원인은 OtherSystem-{day}-{i}입니다."])
        _finalize(tmp_path, f"busy-{day}", "C:/equipment/west/monitor", turns, day=day, title="장비 경보 화면")
    text = search("What event name explained the missing row on the 별누리 alarm screen?")
    assert "InvalidPayload" in text and "OtherSystem" not in text


def _register_product_sessions(root, cwd):
    for i, note in enumerate(("월말 정산", "주말 근무")):
        _finalize(root, f"head-{i}", cwd, ["준비 상태", "신청 안내는 내일입니다."], title=f"달맞이공방 {note}")


def test_korean_project_question_needs_both_a_symbol_and_its_context(tmp_path, search):
    cwd = "/not-public/civic/scheduling"
    _register_product_sessions(tmp_path, cwd)
    _finalize(tmp_path, "audit", cwd, [
        "What happened last Friday?",
        "The desk saw ReservationVoided. The reservation was cancelled but its seat was still occupied.",
        "Were there other messages?",
        "PrinterOffline explains why we had no receipts.",
        "Did registration open?",
        "The reservation screen shows the number of available seats.",
    ], title="Friday incident report")
    query = "달맞이공방 좌석 예약 화면에 빈자리가 없던 날 어떤 기호가 나왔어?"
    result = search(query)
    assert "ReservationVoided" in result
    assert "PrinterOffline" not in result and "number of available" not in result
    _finalize(tmp_path, "other", "/not-public/civic/transport", ["다른 일", "검토"], title="달맞이공방 현황")
    assert "ReservationVoided" not in search(query)
    assert "ReservationVoided" in search(query, workspace=cwd)


def test_korean_document_locations_can_span_separate_english_sessions(tmp_path, search):
    cwd = "/not-public/forms"
    _register_product_sessions(tmp_path, cwd)
    _finalize(tmp_path, "open", cwd, [
        "Where is the paperwork?", "Blank forms are in the wall cabinet.",
        "Are the chairs ready?", "The empty chairs are in the hall.",
    ], title="Morning handover")
    _finalize(tmp_path, "close", cwd, [
        "Closing procedure?", "Completed forms go in the blue safe after the tally.",
        "Other agenda?", "The forms have a new logo.",
    ], title="Evening handover")
    result = search("달맞이공방 작성 전 신청서와 집계를 마친 신청서는 각각 어디에 두지?")
    assert "wall cabinet" in result and "blue safe" in result
    assert "chairs" not in result and "new logo" not in result


@pytest.mark.parametrize("direct", ["/not-public/forms", "/not-public/separate"])
def test_direct_evidence_survives_an_unrelated_title_and_competing_form(tmp_path, search, direct):
    cwd = "/not-public/forms"
    _register_product_sessions(tmp_path, cwd)
    query = "달맞이공방 행사 등록 전에 쓰는 빈 신청서는 어디에 보관하기로 했어?"
    _finalize(tmp_path, "indirect", cwd, [
        "Rules", "Blank reimbursement forms require a blue signature. Unfilled forms cannot be scanned.",
        "Desk", "Blank reimbursement forms are stored in the wrong cabinet.",
        "Forms", "Completed registration forms are in the red box.",
        "Address", "Blank registration forms require a signature. The pen is in the drawer.",
    ], title="Office handover")
    assert not search(query)
    _finalize(tmp_path, "native", direct, [
        query, "빈 신청서는 로비 접수대 옆 투명 서랍에 보관합니다.",
    ], title="등록 창구 정리")
    text = search(query)
    assert "투명 서랍" in text and "reimbursement" not in text and "red box" not in text


def test_module_name_in_a_passing_check_is_not_an_alarm_symbol(tmp_path, search):
    cwd = "/not-public/facility"
    _register_product_sessions(tmp_path, cwd)
    _finalize(tmp_path, "lights", cwd, [
        "Corridor check", "During the corridor lighting check, the display listed LampHealth as a module. "
        "The controller passed the routine test.",
    ], title="Facility inspection")
    result = search("달맞이공방 복도 조명 장비 점검에서 화면에 뜬 경고 기호가 뭐였어?")
    assert "LampHealth" not in result


@pytest.mark.parametrize("source", [
    "/documents/별누리", r"C:\docs\별누리", "별누리.py", "data-별누리", "석양/별누리/report",
    "'별누리'", "‘별누리’", "the literal \x60별누리\x60", "another 제품 called 별누리", "Lumen and 별누리",
])
def test_paths_literals_and_competing_names_cannot_infer_a_workspace(source):
    from agent_context_substrate.knowledge_relevance import KnowledgeQuery

    question = KnowledgeQuery.parse(f"Where does {source} put the folder picker after a file move?")
    assert not question.bilingual_name


def test_paired_names_and_a_specific_property_survive_a_change_of_language(tmp_path, search):
    cwd = "C:/support/oncall"
    _local_titles(tmp_path, cwd)
    _finalize(tmp_path, "printer", cwd, [
        "작업 지시서 표식은?", "교정용 문서의 오른쪽 여백에 워터마크를 둡니다.",
        "견본은 언제 전달해?", "교정용 문서 전달은 금요일입니다.",
    ], title="교정 문서 인쇄")
    text = search("At Star Works (별누리), where does the proof label go on the document before delivery?")
    assert "오른쪽 여백" in text and "금요일" not in text


def test_earlier_fix_is_not_app_verification_and_later_proof_is_current(tmp_path, search):
    cwd = "C:/work/Kestrel"
    question = "지난번 Codex 훅 오류 해결됐어?"
    _finalize(tmp_path, "first", cwd, [
        "지난번 Codex 훅 오류를 수정하고 검증해줘.",
        "Codex 훅 오류는 55fa2a1 커밋에서 수정했습니다. 임시 큐 등록은 성공했습니다. "
        "실제 앱 Stop 수집은 아직 미확인입니다. 다음 작업은 실제 앱에서 Stop 수집을 확인하는 것입니다.",
    ], day=2)
    interim = search(question)
    assert "55fa2a1" in interim and "임시 큐 등록" in interim and "미확인" in interim
    _finalize(tmp_path, "second", cwd, [
        "Codex 훅 오류를 실제 앱에서 검증해줘.",
        "실제 앱의 Codex 훅 Stop 수집에 성공했습니다. 큐 등록과 복구 파일 생성까지 확인했습니다.",
    ], day=4)
    for q in (question, "Codex 훅 실제 앱 Stop 수집 현재 상태는?"):
        now = search(q)
        assert "수집에 성공했습니다" in now and "미확인" not in now
        assert "수집에 성공했습니다" in search(q, limit=1)
    assert "미확인" in search(question, include_history=True)
    assert "미확인" in search("Codex 훅 오류 수정 이력은?")
    assert "55fa2a1" in search("Codex 훅 오류를 수정한 커밋은?")
    _finalize(tmp_path, "third", cwd, [
        "Codex 훅 오류를 실제 앱에서 검증해줘.",
        "실제 앱의 Codex 훅 Stop 수집에 실패했습니다. 큐 등록 오류를 확인했습니다.",
    ], day=5)
    after_failure = search(question)
    assert "수집에 실패했습니다" in after_failure and "수집에 성공했습니다" not in after_failure
    assert "수집에 성공했습니다" in search(question, include_history=True, limit=15)


def test_current_status_requires_a_later_report_for_the_identical_step(tmp_path, search):
    cwd = "C:/work/first/Kestrel"
    request = "Verify the Osprey archive upload."
    question = "What is the Osprey archive upload status?"
    _finalize(tmp_path, "first", cwd, [request, "The Osprey archive upload is still unverified."], day=5)
    for i, (where, day, statement) in enumerate((
        ("C:/work/second/Kestrel", 6, "The Osprey archive upload succeeded."),
        (cwd, 5, "The Osprey archive upload succeeded."),
        (cwd, 4, "The Osprey archive upload succeeded."),
        (cwd, 6, "The Osprey archive upload succeeded in a sandbox."),
        (cwd, 7, "Example output. The Osprey archive upload succeeded."),
        (cwd, 8, "The Osprey archive upload might have succeeded."),
    )):
        _finalize(tmp_path, f"sample-{i}", where, [request, statement], day=day)
    assert "unverified" in search(question, limit=30)
    _finalize(tmp_path, "confirmed", cwd, [request, "The Osprey archive upload succeeded."], day=10)
    assert "unverified" not in search(question, limit=30)
    assert "unverified" in search(question, include_history=True, limit=30)


def test_specific_step_passes_again_after_failure_without_erasing_another_issue(tmp_path, search):
    cwd = "C:/work/Kestrel"
    request = "Verify the Osprey archive upload."
    question = "What is the Osprey archive upload status?"
    _finalize(tmp_path, "broken", cwd, [request, "The Osprey archive upload failed."], day=3)
    _finalize(tmp_path, "partial", cwd, [request, "I confirmed the Osprey archive upload."], day=4)
    assert "upload failed" in search(question)
    _finalize(tmp_path, "passed", cwd, [request, "The Osprey archive upload succeeded."], day=5)
    _finalize(tmp_path, "backup", cwd, [request, "The Osprey backup archive upload failed."], day=6)
    current = search(question, limit=12)
    assert "archive upload succeeded" in current and "backup archive upload failed" in current
    assert "Osprey archive upload failed" not in current
    assert "Osprey archive upload failed" in search(question, include_history=True, limit=12)


@pytest.mark.parametrize("prompt, reply, status, first, other, missing, ok", [
    ("Verify relay failover on the {} unit.", "Relay failover {}.", "What is the relay failover status on the {} unit?",
     "backup", "primary", "is still unverified", "succeeded"),
    ("점검은 {} 컨베이어 절체를 확인해 줘.", "컨베이어 절체{}.", "{} 컨베이어 절체 현재 상태는?",
     "동관", "서관", "는 아직 미확인입니다", "에 성공했습니다"),
])
def test_status_uses_device_from_its_own_request(tmp_path, search, prompt, reply, status, first, other, missing, ok):
    _finalize(tmp_path, "east", "C:/work/Kestrel", [prompt.format(first), reply.format(missing)], day=1)
    _finalize(tmp_path, "west", "C:/work/Kestrel", [prompt.format(other), reply.format(ok)], day=2)
    earlier, recent = search(status.format(first)), search(status.format(other))
    assert missing in earlier and ok not in earlier
    assert ok in recent and missing not in recent


@pytest.mark.parametrize("original, later, marker, specific", [
    ("In production. Relay failover is still unverified.", "In staging. Relay failover succeeded.",
     "unverified", "production"),
    ("This status refers to the live system. Relay failover is still unverified.",
     "I used a simulated controller. Relay failover succeeded.", "unverified", "live system"),
    ("Relay failover is still unverified. Relay failover succeeded after the cable replacement; "
     "receipt-19 records the waveforms.", "Relay failover succeeded.", "receipt-19", ""),
])
def test_status_preserves_environment_and_intermediate_proof(tmp_path, search, original, later, marker, specific):
    for day, answer in enumerate((original, later), 1):
        _finalize(tmp_path, f"stage-{day}", "C:/work/Kestrel", ["Verify relay failover.", answer], day=day)
    combined = search("What is the relay failover status?")
    assert marker in combined and "succeeded" in combined
    if specific:
        actual = search(f"What is the {specific} relay failover status?")
        assert marker in actual and "succeeded" not in actual


def test_only_project_name_is_in_the_working_directory(tmp_path, search):
    _finalize(tmp_path, "one", r"D:\not-public\Zephyr", [
        "Can you check the problem?", "The font fallback uses an alias to avoid redistributing each typeface.",
    ])
    _finalize(tmp_path, "two", "/tmp/ZephyrNext", [
        "왜 폰트 별칭을 써?", "This other project uses font aliases for portability only.",
    ])
    answer = search("Zephyr 폰트 별칭을 쓰는 이유가 뭐였어?")
    assert "typeface" in answer and "portability" not in answer


@pytest.mark.parametrize("other", ["/outside/zephyr-client", "/outside/Zephyr", "/outside/zephyr-dashboard"])
def test_short_name_needs_repeat_evidence_and_a_unique_checkout(tmp_path, search, other):
    cwd = "/not-public/zephyr-dashboard"
    query = "Zephyr에서 글꼴 별칭을 쓰는 이유가 뭐였지?"
    _finalize(tmp_path, "r1", cwd, [
        "Can you check the problem?", "The font uses an alias to avoid redistributing each typeface.",
        "추가 검토", "다른제품 프로그램에서 글꼴 별칭을 쓰는 이유는 IncompatibleLayout 때문입니다.",
    ])
    assert "typeface" not in search(query)
    _finalize(tmp_path, "r2", cwd, ["나머지 작업", "출시는 승인 대기 중입니다."])
    result = search(query)
    assert "typeface" in result and "IncompatibleLayout" not in result and "출시" not in result
    assert "typeface" not in search(query, include_history=True)
    assert "typeface" not in search("Zephyr에서 휴대전화에 보낸 초대 문자는 몇 건이야?")
    _finalize(tmp_path, "r3", other, ["안내문 검토", "다음 교대는 저녁입니다."])
    assert "typeface" not in search(query)
    assert "typeface" in search(query, workspace=cwd)
    assert "typeface" not in search(query, workspace=other)


def test_short_name_in_another_header_prevents_implicit_scope(tmp_path, search):
    cwd = r"C:\not-public\Zephyr_Studio"
    for sid in ("s1", "s2"):
        _finalize(tmp_path, sid, cwd, ["점검", "디스크 경보 코드는 StorageLimit입니다."])
    _finalize(tmp_path, "s3", "/tools/other", ["정비", "켜짐"], title="Zephyr 검토")
    query = "Zephyr 디스크 경보 코드가 뭐였어?"
    assert "StorageLimit" not in search(query)
    assert "StorageLimit" in search(query, workspace=cwd)


@pytest.mark.parametrize("mention", ["request", "answer"])
def test_direct_product_mention_elsewhere_beats_short_folder_name(tmp_path, search, mention):
    cwd = "/not-public/mallow-studio"
    for sid in ("s1", "s2"):
        _finalize(tmp_path, sid, cwd, [
            "글꼴 점검", "사내 템플릿에서 글꼴 별칭을 쓰는 이유는 지면 절약입니다.",
        ])
    name = "Mallow"
    _finalize(tmp_path, "s3", "/not-public/notes", [
        ("Mallow " if mention == "request" else "") + "글꼴 별칭 점검",
        (name if mention == "answer" else "이 도구") + "에서 글꼴 별칭을 쓰는 이유는 복제 제한 때문입니다.",
    ])
    query = "Mallow에서 글꼴 별칭을 쓰는 이유가 뭐였지?"
    result = search(query)
    assert "복제 제한" in result and "지면 절약" not in result
    assert "지면 절약" in search(query, workspace=cwd)


@pytest.mark.parametrize(("request_text", "answer", "query", "primary", "proof"), [
    ("스테이징 전송 시험 준비",
     "스테이징 전송 시험에는 요청 28건을 재생합니다. `checks/ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
     "스테이징 전송 시험에서 몇 건을 재생하고 어떤 파일을 남겨야 해?", "28건", "checks/ids.csv"),
    ("Plan the staging import test",
     "In staging, replay 32 records for the import test. For acceptance, save the record IDs in `checks/runs-v3.csv`.",
     "How many records for the staging import test and which file should we save?", "32 records", "checks/runs-v3.csv"),
])
def test_count_and_requested_acceptance_record_in_one_reply(
    tmp_path, search, request_text, answer, query, primary, proof,
):
    _finalize(tmp_path, "record", "/not-public/transfers", [request_text, answer])
    preview = search(query)
    assert primary in preview and proof in preview


@pytest.mark.parametrize("extra", [
    "`checks/ids.csv`에 운영 환경 결과를 기록하는 것이 통과 조건입니다.",
    "`prod/ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
    "`checks/ids.csv`에 Canvas 결과를 기록하는 것이 통과 조건입니다.",
    "`checks/ids.csv`에 이전 결과를 기록하는 것이 통과 조건입니다.",
    "`checks/ids.csv`에 실패한 6건의 결과를 기록하는 것이 통과 조건입니다.",
    "\n`checks/ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
    "`checks/ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다. 이 기준은 철회했습니다.",
    "`checks/ids.csv`와 `checks/other.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
    "`../ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
    "`/tmp/ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
    r"`C:\temp\ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
])
def test_acceptance_record_never_adds_another_quantity_scope_or_private_path(extra):
    from agent_context_substrate.knowledge_relevance import KnowledgeQuery

    query = KnowledgeQuery.parse("스테이징 전송 시험에서 몇 건을 재생하고 어떤 파일을 남겨야 해?")
    answer = "스테이징 전송 시험에는 요청 28건을 재생합니다"
    assert query.record_preview(answer, f"{answer}. {extra}") == answer


def test_count_only_does_not_request_the_adjacent_file(tmp_path, search):
    _finalize(tmp_path, "record", "/not-public/transfers", [
        "스테이징 전송 시험 준비",
        "스테이징 전송 시험에는 요청 28건을 재생합니다. `checks/ids.csv`에 처리 결과를 기록하는 것이 통과 조건입니다.",
    ])
    answer = search("스테이징 전송 시험에서 몇 건을 재생해야 해?")
    assert "28건" in answer and "ids.csv" not in answer


def test_explicit_error_symbol_can_have_a_different_application_name(tmp_path, search):
    _finalize(tmp_path, "app", "/not-public/printer", [
        "고장 확인", "Canvas 프로그램에서 SheetSlotLost 오류는 급지 트레이가 비어 있을 때 발생합니다.",
    ])
    assert "급지 트레이" in search("SheetSlotLost 오류가 발생하는 조건은 뭐야?")


def test_explicit_error_name_avoids_reading_unrelated_headers(tmp_path, monkeypatch):
    if not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required")
    from agent_context_substrate import session_start

    unrelated = []
    for sid in ("a1", "a2", "a3"):
        _, raw = _finalize(tmp_path, sid, "/not-public/nimbus-studio", ["점검", "기록을 보관했습니다."])
        unrelated.append(raw)
    _finalize(tmp_path, "z1", "/not-public/printer", [
        "인쇄 오류 확인", "SheetSlotLost 오류는 급지 트레이가 비어 있을 때 발생합니다.",
    ])
    refresh_conversation_index(tmp_path)
    opened = []
    read = session_start._read_session_header

    def observe(raw):
        opened.append(raw)
        return read(raw)

    monkeypatch.setattr(session_start, "_read_session_header", observe)
    hits = search_knowledge("SheetSlotLost 오류가 발생하는 조건은 뭐야?", mode="conversation",
                            project_root=tmp_path, wiki_root=tmp_path / "wiki")
    assert hits and "급지 트레이" in hits[0].snippet
    assert not set(opened).intersection(unrelated)


@pytest.mark.parametrize("product", ["", "Canvas", "Mallow-Writer"])
def test_a_matching_direct_mention_cannot_hide_later_mentions_outside_the_folder(tmp_path, search, product):
    prefix = f"{product} 프로그램 " if product else ""
    for sid in ("a1", "a2"):
        _finalize(tmp_path, sid, "/not-public/mallow-studio", [
            "Mallow 초기화 검토", "설정 화면을 확인했습니다.",
            prefix + "글꼴 점검", "사내 템플릿에서 글꼴 별칭을 쓰는 이유는 지면 절약입니다.",
        ])
    _finalize(tmp_path, "z1", "/not-public/printing", [
        "Mallow 글꼴 별칭 점검", "Mallow에서 글꼴 별칭을 쓰는 이유는 복제 제한 때문입니다.",
    ])
    answer = search("Mallow에서 글꼴 별칭을 쓰는 이유가 뭐였지?")
    assert "복제 제한" in answer
    # An unnamed follow-up can still refer to Mallow. A named switch cannot.
    if product:
        assert "지면 절약" not in answer


def test_short_name_recognizes_verified_full_product_but_not_a_sibling(tmp_path, search):
    cwd = "/not-public/mallow-studio"
    _finalize(tmp_path, "s1", cwd, [
        "글꼴 별칭 점검", "Mallow-Studio 프로그램에서 글꼴 별칭을 쓰는 이유는 복제 제한 때문입니다.",
        "글꼴 별칭 점검", "Mallow-Writer 프로그램에서 글꼴 별칭을 쓰는 이유는 지면 절약입니다.",
    ])
    _finalize(tmp_path, "s2", cwd, ["설정 확인", "Mallow_Studio uses font aliases for portability."])
    answer = search("Mallow에서 글꼴 별칭을 쓰는 이유가 뭐였지?")
    assert "복제 제한" in answer and "portability" in answer and "지면 절약" not in answer


def test_partial_withdrawal_cannot_silently_remove_a_competing_folder(tmp_path):
    from agent_context_substrate.workspace_evidence import short_workspace_hints

    exports = {}
    for sid, folder in (("s1", "mallow-a"), ("s2", "mallow-a"), ("s3", "mallow-b")):
        _, exports[sid] = _finalize(tmp_path, sid, f"/not-public/{folder}", ["점검", "준비 중"])
    assert short_workspace_hints("Mallow", exports, {"s3"}) is None
    exports.pop("s3")
    assert short_workspace_hints("Mallow", exports, {"s2"}) is None
    assert short_workspace_hints("Mallow", exports, set()) is not None


@pytest.mark.parametrize("where", [
    "D:/work/Zephyr", "/Zephyr/mixed", "Zephyr\\build", "Zephyr.py", "Zephyr-fox",
    "'Zephyr'", "\x60Zephyr\x60", "Zephyr코드", "Zephyr and Nimbus", "The", "Python", "Desktop", "Server",
])
def test_short_name_is_not_a_path_symbol_or_alternative(where):
    from agent_context_substrate.knowledge_relevance import KnowledgeQuery

    assert not KnowledgeQuery.parse(f"Why does {where} use a font alias?").short_name


def test_no_number_from_an_unrelated_operation_in_the_same_workspace(tmp_path, search):
    _finalize(tmp_path, "one", "/not-public/Zephyr", [
        "Upload check", "The staging upload latency was 203 ms.",
        "User login in production", "The production login latency was 112 ms.",
    ])
    assert not search("Zephyr staging 로그인 지연 몇 ms?")
    assert not search("Zephyr checkout latency in ms?")
    assert "203 ms" in search("Zephyr staging 업로드 지연 몇 ms?")
    assert "112 ms" in search("Zephyr production 로그인 지연 몇 ms?")


def test_two_requested_artifacts_can_have_separate_sources(tmp_path, search):
    root = "/not-public/Zephyr"
    _finalize(tmp_path, "before", root, [
        "자료실 재고 비교 교육 준비", "변경하지 않고 비교하는 경로는 `inventory --dry-run`입니다.",
    ])
    _finalize(tmp_path, "after", root, [
        "Where can I review inventory results?", "Use the workbook's Receiving worksheet.",
    ])
    _finalize(tmp_path, "noise", root, [
        "교육 자료실 준비", "자료실 비교 결과 검토는 내일입니다.",
        "결과 확인", "비교 결과 내보내기 헤더는 sheet_columns.py에서 바꿀 수 있습니다.",
    ], day=6)
    result = search("Zephyr 자료실 재고 비교 명령어랑 결과를 확인할 워크북 탭을 알려줘.", limit=2)
    assert "inventory --dry-run" in result and "Receiving" in result


def test_handoff_prioritizes_the_open_step_and_its_own_lettered_location(tmp_path, search):
    root = "/not-public/Zephyr"
    _finalize(tmp_path, "handoff", root, [
        "A홀에서 대여 장비를 어디부터 확인해?", "재부팅 검사부터 다시 시작합니다. 카운터가 0인지 확인합니다.",
        "B홀에서는?", "유선 연결 검사부터 다시 시작합니다. 첫 연결 시간을 적습니다.",
    ])
    _finalize(tmp_path, "noise", root, [
        "장비 현황", "A홀 장비 대여 교대 일정을 게시했습니다.",
    ], day=6)
    result = search("Zephyr A홀 대여 장비 교대했어. 어디부터 다시 확인하지?", limit=1)
    assert "재부팅" in result and "유선" not in result
    assert "재부팅" not in search("Zephyr B홀 대여 장비 교대했어. 어디부터 다시 확인하지?")


def test_numbered_document_label_keeps_the_following_instruction(tmp_path, search):
    _finalize(tmp_path, "pages", "/not-public/Zephyr", [
        "P1 목차의 대상이 어디야?", "P1은 원본 도면 색인입니다. 표지 다음 장의 QR 마크 옆에 있습니다.",
    ])
    text = search("Zephyr P1 목차 링크는 도면 어디로 가?")
    assert "원본 도면 색인" in text and "QR 마크" in text
    assert EvidenceScope.parse("Zephyr P1 페이지 응답 시간은 몇 ms?").percentiles == {"1"}
    assert EvidenceScope.parse("Zephyr P95 지연 시간").percentiles == {"95"}
    assert EvidenceScope.parse("Zephyr 페이지 1백분위").percentiles == {"1"}


def test_workspace_does_not_supply_a_missing_part_of_a_claim(tmp_path, search):
    _finalize(tmp_path, "one", "/not-public/Juniper", [
        "Configuration", "The staging upload timeout is 7900 ms.",
        "Check staging", "The staging upload failed, and backup took 123 ms in staging.",
        "Check stage-2", "The stage-2 diode settle time is 18 ms.",
        "Release notes", "Ubuntu 24.04 x86_64 passed, but Ubuntu 22.04 arm64 passed.",
        "Check code", "The notification entry point is publish_notice in alerts.py.",
        "Rationale", "It retries because a locked file may have changed since the last backup.",
    ])
    for question in (
        "What is the Juniper staging upload latency in ms?",
        "What is the current Juniper stage-1 diode settle time in ms?",
        "Which release supports Juniper arm64 Ubuntu 24.04 install?",
        "Which function handles the Juniper checksum?",
        "Why does Juniper refresh the lease token?",
    ):
        assert not search(question), question
    _finalize(tmp_path, "two", "/not-public/Juniper", [
        "Test matrix", "Release 13 installs on arm64 Ubuntu 24.04. Release 15 works on x86_64 Ubuntu 22.04.",
    ])
    answer = search("Which release supports Juniper Ubuntu 24.04 arm64 install?")
    assert "Release 13" in answer and "Release 15" not in answer


def test_measurements_require_the_requested_media_type(tmp_path, search):
    _finalize(tmp_path, "one", "/not-public/Juniper", [
        "Media tests", "The staging video upload latency was 625 ms.",
        "다른 파일은?", "스테이징에서 사진 업로드 지연은 32 ms였어요.",
    ])
    answer = search("What was the Juniper staging image upload latency in ms?")
    assert "32 ms" in answer and "625" not in answer
    assert not search("What was the Juniper staging audio upload latency in ms?")


def test_explicit_other_subject_beats_the_folder_and_generic_noun_does_not(tmp_path, search):
    _finalize(tmp_path, "one", "/not-public/Juniper", [
        "Check disk use", "Saffron uses a font alias because its fonts are large.",
        "Check the change", "For Saffron, the font alias is needed to limit disk use.",
        "What else?", "The Saffron service uses a font alias because its fonts are large.",
        "Which font?", "For Saffron Studio, a font alias would be helpful.",
        "Another option?", "Fonts use aliases to avoid redistributing font files.",
    ])
    evidence = search("Why does Juniper use a font alias?")
    assert "redistributing" in evidence and "Saffron" not in evidence
    assert not search("Why does Juniper Depot use a font alias?")


def test_a_different_operation_or_device_does_not_retire_prior_evidence(tmp_path, search):
    _finalize(tmp_path, "one", "/not-public/Juniper", [
        "Why keep this?", "The upload path picker saves to disk to avoid rescanning.",
        "Check the instrument", "The staging chamber beta diode settle time was 130 ms.",
    ])
    _finalize(tmp_path, "two", "/not-public/Juniper", [
        "What's new?", "We replaced the download path picker. It now saves to disk for file recovery.",
        "Check the instrument", "We corrected the staging chamber alpha diode settle time to 920 ms.",
    ], day=7)
    evidence = search("Why does the latest Juniper upload path picker save to disk?")
    assert "avoid rescanning" in evidence and "download" not in evidence
    evidence = search("Juniper staging diode settle time in ms?")
    assert "130 ms" in evidence and "920 ms" in evidence
    current = search("Current Juniper staging diode settle time in ms?")
    assert "130 ms" in current and "920 ms" in current
    alpha = search("Juniper staging chamber alpha diode settle time in ms?")
    assert "130 ms" not in alpha and "920 ms" in alpha


@pytest.mark.skipif(not fts5_trigram_available(), reason="SQLite FTS5 trigram required")
def test_partial_withdrawal_still_allows_unrelated_translated_answer(tmp_path, monkeypatch):
    from agent_context_substrate import conversation_index
    from agent_context_substrate.withdrawals import WithdrawnSession

    _finalize(tmp_path, "partial", "/not-public/Juniper", [
        "Decision", "The font alias avoids the duplicate typeface.",
        "Buffer", "The buffer count is seventy.",
    ])
    monkeypatch.setattr(conversation_index, "withdrawn_sources", lambda *args, **kwargs: {
        "partial": WithdrawnSession(message_ids=frozenset({4}), texts=("the buffer count is seventy",),
                                    rows=[("the buffer count is seventy", [4])]),
    })
    hits = search_knowledge("Juniper 폰트 별칭을 쓰는 이유?", project_root=tmp_path,
                            wiki_root=tmp_path / "wiki", mode="conversation")
    assert len(hits) == 1 and "typeface" in hits[0].snippet
    opened = expand_hit(hits[0].hit_id, project_root=tmp_path, wiki_root=tmp_path / "wiki")
    assert "seventy" not in opened.content


def test_explicit_revision_beats_inherited_topic_but_history_still_works(tmp_path, search):
    _finalize(tmp_path, "older", "/not-public/Zephyr", [
        "Confirm staging settings", "The staging worker used \x60refresh_ms: 4700\x60.",
    ])
    _finalize(tmp_path, "newer", "/not-public/Zephyr", [
        "Update staging settings", "We corrected the staging worker to \x60refresh_ms: 900\x60.",
        "What about logins?", "The staging login timeout is 300 ms.",
    ], day=9)
    query = "Zephyr 최종 staging 갱신 간격 몇 ms?"
    answer = search(query)
    assert "900" in answer and "4700" not in answer and "300 ms" not in answer
    assert "4700" in search(query, include_history=True)


def test_replaced_workflow_requires_confirmation_and_source_order(tmp_path, search):
    _finalize(tmp_path, "v1", "/not-public/Zephyr", [
        "First version", "The form is sent automatically on reconnect.",
    ])
    _finalize(tmp_path, "v2", "/not-public/Zephyr", [
        "Is this approved?", "If approved, the form flow may be replaced and now require manual reconnect.",
    ], day=6)
    query = "Zephyr 최신 연결 방식에서 폼은 작업자 조작이 필요해?"
    assert "automatically" in search(query)
    _finalize(tmp_path, "v3", "/not-public/Zephyr", [
        "Record the release", "We replaced the form flow. On reconnect the operator must now tap Confirm.",
    ], day=7)
    answer = search(query)
    assert "tap Confirm" in answer and "automatically" not in answer
    assert "automatically" in search(query, include_history=True)


def test_legacy_packet_uses_only_an_id_checked_finalized_source(tmp_path):
    packet, raw = _finalize(tmp_path, "plain", "/not-public/Zephyr", [
        "Short update", "The receipt queue now persists to disk.",
    ])
    old = json.loads(packet.read_text(encoding="utf-8"))
    assert old.pop("workspace_key") == workspace_key("/tmp/Zephyr")
    packet.write_text(json.dumps(old), encoding="utf-8")
    before = packet.read_bytes()

    def search():
        return search_knowledge("Zephyr 영수증 대기열은?", project_root=tmp_path, wiki_root=tmp_path / "wiki")

    assert "receipt" in search()[0].snippet
    assert packet.read_bytes() == before
    obj = json.loads(raw.read_text(encoding="utf-8"))
    obj["session"]["id"] = "another"
    raw.write_text(json.dumps(obj), encoding="utf-8")
    assert not search()


@pytest.mark.skipif(not fts5_trigram_available(), reason="SQLite FTS5 trigram required")
@pytest.mark.parametrize("version", [9, 11, 12, 13, 14, 15, 16])
def test_existing_positions_survive_workspace_key_migration(tmp_path, version):
    _finalize(tmp_path, "old", "/not-public/Zephyr", ["Can you check?", "The new setting is refresh_ms=321."])
    refresh_conversation_index(tmp_path)
    sql = "SELECT session, position, role, body, message_id, request_id FROM passages ORDER BY position"
    with closing(sqlite3.connect(conversation_index_path(tmp_path))) as db:
        before = db.execute(sql).fetchall()
        db.execute(f"PRAGMA user_version={version}")
        db.execute("UPDATE passages SET unit_mask=0")
        if version == 11:
            db.execute("DROP TABLE sessions")
            db.execute("CREATE TABLE sessions(session TEXT PRIMARY KEY, stamp TEXT, workspace_key TEXT)")
        else:
            db.execute("UPDATE sessions SET workspace_key=''")
        db.commit()
    assert refresh_conversation_index(tmp_path).updated == 1
    with closing(sqlite3.connect(conversation_index_path(tmp_path))) as db:
        assert db.execute(sql).fetchall() == before
        assert db.execute("SELECT workspace_key FROM sessions").fetchone()[0] == workspace_key("/tmp/Zephyr")
        assert db.execute("SELECT missing_cwd FROM sessions").fetchone()[0] == 0
        assert db.execute("SELECT unit_mask FROM passages WHERE role='assistant'").fetchone()[0]


@pytest.mark.parametrize("text", ['"response_ms": 3.5', 'job-retry-ms=500', 'refresh_ms : "250"'])
def test_assigned_unit_is_discoverable_by_the_index(text):
    unit = EvidenceScope.parse("How many milliseconds?")
    assert unit.unit.search(text) and measurement_mask(text) & unit.unit_bit
    assert not unit.unit.search("items: 8675")
    assert not unit.unit.search("example_ms = 345sec")


@pytest.mark.parametrize(("query", "old", "new", "expected", "retired"), [
    ("현미경 슬라이드 인수 검수는 누가 맡아?", "현미경 슬라이드 인수 검수는 접수 담당자가 맡습니다.",
     "인수 업무를 이관했습니다. 현미경 슬라이드 인수 검수는 교대 감독자가 맡습니다.", "교대 감독자", "접수 담당자"),
    ("Cinnabar 현재 샘플 인수 서명은 누가 해?", "샘플 인수 서명은 현장 작업자가 직접 합니다.",
     "샘플 인수 서명은 오늘부터 품질 담당자에게 넘겼습니다.", "품질 담당자", "현장 작업자"),
    ("현행 기준에서 이전 출고 양식의 회귀 테스트에도 수기 서명이 필요해?",
     "출고 양식의 회귀 테스트에는 수기 서명이 필수입니다.",
     "출고 양식 회귀 테스트에서 수기 서명 방식을 폐기했습니다. 새 기준은 아직 정해지지 않았습니다.",
     "폐기", "필수입니다"),
    ("Cinnabar 현재 라벨 렌더링 지연은 몇 ms야?", "라벨 렌더링 지연은 180 ms입니다.",
     "라벨 렌더링 방식을 폐기했습니다. 현재 전처리만 하고 렌더링 지연은 측정하지 않습니다.",
     "측정하지", "180 ms"),
    ("작업대 진동 경고 임계치는?", "작업대 진동 경고 임계치는 40으로 두었습니다.",
     "재검사 후 작업대 진동 경고 임계치를 28로 낮췄습니다.", "28", "40"),
])
def test_effective_change_without_an_english_subject(tmp_path, search, query, old, new, expected, retired):
    _finalize(tmp_path, "earlier", "/not-public/Cinnabar", ["기존 절차를 문서화해 줘", old])
    _finalize(tmp_path, "revision", "/not-public/Cinnabar", ["변경 결과를 적어 줘", new], day=9)
    answer = search(query)
    assert expected in answer and retired not in answer
    assert retired in search(query, include_history=True)


def test_change_of_another_step_does_not_hide_the_requested_rule(tmp_path, search):
    _finalize(tmp_path, "shelves", "/tmp/Garnet", [
        "점검 기준", "현장 태블릿 회귀 테스트에서 부품 선반의 안전 확인 서명을 종이로 받습니다.",
    ])
    _finalize(tmp_path, "lab", "/tmp/Garnet", [
        "점검 변경", "현장 태블릿 회귀 테스트에서 실험 시작 서명 방식을 폐기했습니다. 이제 전자 서명만 받습니다.",
    ], day=9)
    answer = search("Garnet 현재 현장 태블릿 회귀 테스트에서 부품 선반 확인 서명은 어떻게 해?")
    assert "종이" in answer


def test_only_an_effective_revision_of_the_same_task_can_retire_evidence(tmp_path, search):
    _finalize(tmp_path, "shelves", "/tmp/Soil", [
        "기준 정리", "토양 채취 기록지에는 검토자가 직접 서명합니다.",
    ])
    for day, (path, message) in enumerate([
        ("Soil", "토양 채취 기록지의 직접 서명을 폐기할 예정입니다."),
        ("Soil", "토양 채취 기록지의 직접 서명을 폐기하지 않았습니다."),
        ("Soil", "토양 채취 기록지의 직접 서명을 폐기한다면 좋겠습니다."),
        ("Other", "토양 채취 기록지의 직접 서명을 폐기했습니다."),
    ], 6):
        _finalize(tmp_path, f"later{day}", "/tmp/" + path, ["업무 문서", message], day=day)
    assert "검토자" in search("현재 토양 채취 기록지의 직접 서명은 누가 해?", limit=10)


def test_effective_cancellation_bound_to_its_own_question_only(tmp_path, search):
    request = "출고 회귀 테스트 결과의 수기 서명 기준을 알려 줘."
    _finalize(tmp_path, "v1", "/tmp/Indigo", [
        "출고 회귀 테스트 결과에 수기 서명이 필요하다는 기준을 기록해.",
        "출고 회귀 테스트 결과에 수기 서명이 필요합니다.",
    ])
    _finalize(tmp_path, "v2", "/tmp/Indigo", [request, "오늘부로 이 절차를 폐기했습니다. 지금부터는 하지 않습니다."], 7)
    answer = search("현재 출고 회귀 테스트 결과에 수기 서명이 필요해?")
    assert "폐기" in answer and "필요" not in answer


def test_unknown_field_in_the_same_task_is_not_answered_by_subject_alone(tmp_path, search):
    _finalize(tmp_path, "v1", "/tmp/Marine", [
        "해수 펌프 원격 점검 알림을 설정해 줘.", "해수 펌프 원격 점검 알림을 평일에만 보내도록 설정했습니다.",
    ])
    assert not search("해수 펌프 원격 점검 알림을 받는 담당자의 전화번호는 뭐야?")
    assert "평일" in search("해수 펌프 원격 점검 알림은 언제 보내?")


def test_a_duration_in_another_sentence_cannot_answer_a_missing_policy(tmp_path, search):
    _finalize(tmp_path, "record", "/work/Truck", [
        "운행 기록 상태", "차량 운행 기록의 보관 기간은 아직 미확정입니다. 검색 화면에는 지난 3일만 나옵니다.",
    ])
    answer = search("차량 운행 기록을 원본 그대로 며칠 저장해? 화면에 나타나는 기간 얘기는 들었어.")
    assert "미확정" in answer and "3일" not in answer
    assert "3일" in search("검색 화면에 며칠 동안의 운행 기록이 나와?")


def test_respond_to_the_requested_charge_only(tmp_path, search):
    _finalize(tmp_path, "upload", "/sandbox/Air", [
        "분석 처리량", "실험 영상은 한 번에 30건까지 올릴 수 있습니다. 예상 처리 시간은 15분입니다.",
        "스토리지 비용", "파일 보관료는 월 7천 원입니다.",
    ])
    query = "실험 영상을 30건 넘게 올리면 추가 요금이 얼마나 붙어?"
    assert not search(query)
    _finalize(tmp_path, "fees", "/sandbox/Air", [
        "실험 영상 업로드 추가 요금", "실험 영상은 30건을 넘기면 건당 100원을 추가로 청구합니다.",
    ], day=7)
    assert "100원" in search(query)


def test_announced_future_schedule_does_not_replace_current_hours(tmp_path, search):
    _finalize(tmp_path, "today", "/work/Ferry", [
        "배편 확인", "수요일 여객선 막차는 18시입니다.",
    ])
    _finalize(tmp_path, "later", "/work/Ferry", [
        "새 시간표 안내", "다음 주부터 수요일 여객선 막차를 16시로 변경했습니다.",
    ], day=8)
    assert "18시" in search("현재 수요일 여객선 막차가 몇 시야?")
    assert "16시" in search("수요일 여객선 막차의 바뀐 일정은 몇 시야?")


def test_explicit_switch_between_recipients_does_not_require_a_proper_name(tmp_path, search):
    _finalize(tmp_path, "notice", "/work/Courier", [
        "도착 공지", "배달 확인 문자는 주문을 등록한 구매자 핸드폰으로 보냅니다.",
    ])
    _finalize(tmp_path, "notice2", "/work/Courier", [
        "도착 안내 변경", "시범 이용 의견을 반영해 이제 배달 확인 문자를 실제 수령인에게 보냅니다.",
    ], day=8)
    result = search("시범 운영 끝난 뒤 택배 도착 문자는 구매자한테 가는 거야 수령인한테 가는 거야?")
    assert "수령인" in result and "구매자" not in result


def test_ongoing_rules_with_different_attributes_do_not_supersede_one_another(tmp_path, search):
    _finalize(tmp_path, "alpha", "/work/Ferry", [
        "객실 온도", "선박 실내 온도 경고 기준은 28도입니다.",
    ])
    _finalize(tmp_path, "beta", "/work/Ferry", [
        "습도 측정", "선박 실내 습도 경고 기준은 75%로 변경했습니다.",
    ], day=8)
    assert "28도" in search("현재 선박 실내 온도 경고 기준은 어떻게 돼?")


def test_calendar_date_is_not_a_duration_or_an_unrelated_number(tmp_path, search):
    _finalize(tmp_path, "calibration", "/work/Marine", [
        "검교정을 준비해 줘.", "냉장 보관 장치 점검일은 아직 정해지지 않았습니다. 결과 보관은 14일입니다.",
    ])
    question = "Marine 냉장 보관 장치 점검 날짜가 며칠로 확정됐어?"
    assert not EvidenceScope.parse(question).quantitative
    assert not search(question)
    _finalize(tmp_path, "booking", "/work/Marine", [
        "장치 점검 예약", "Marine 냉장 보관 장치 점검 날짜는 2026-09-18로 확정됐습니다.",
    ], day=6)
    assert "2026-09-18" in search(question)


def test_denial_of_change_or_an_instruction_cannot_cancel_a_known_rule(tmp_path, search):
    _finalize(tmp_path, "old", "/work/Depot", [
        "인수 절차", "냉장 반송 택배 포장 점검 담당자는 야간 조장입니다.",
    ])
    _finalize(tmp_path, "note", "/work/Depot", [
        "이후 이력", "냉장 반송 택배 포장 점검 담당자를 변경한 적은 없습니다.",
        "증거 확인", "냉장 반송 택배 포장 점검 담당자를 변경했다고 볼 근거가 없습니다.",
        "절차 설명", "냉장 반송 택배 포장 점검 담당자를 변경한 뒤에 매뉴얼에 반영하세요.",
    ], day=9)
    assert "야간 조장" in search("현재 냉장 반송 택배 포장 점검 담당자는 누구야?")


def test_night_policy_cannot_supersede_daytime(tmp_path, search):
    _finalize(tmp_path, "day", "/work/Coral", [
        "촬영 설정", "주간 해저 카메라 촬영 시작 허용 횟수는 3회입니다.",
    ])
    _finalize(tmp_path, "night", "/work/Coral", [
        "촬영 설정", "야간 해저 카메라 촬영 시작 허용 횟수는 1회로 변경했습니다.",
    ], day=9)
    answer = search("현재 해저 카메라 촬영 시작 허용 횟수는 몇 회야?")
    assert "3회" in answer and "1회" in answer


def test_present_measurement_survives_reference_to_upcoming_release(tmp_path, search):
    _finalize(tmp_path, "stamp", "/work/Gannet", [
        "배치 상태 화면", "내일 배포를 앞두고 현재 배치 상태 화면 렌더링 지연은 70 ms입니다.",
    ])
    assert "70 ms" in search("현재 Gannet 배치 상태 화면 렌더링 지연은 몇 ms야?")


def test_unrelated_price_in_another_clause_is_not_a_quote(tmp_path, search):
    _finalize(tmp_path, "meal", "/work/Canteen", [
        "신청 업무", "구내 식당 식권 재발급 신청 양식을 바꿨습니다. 점심 배달은 9000원입니다.",
    ])
    assert not search("현재 구내 식당 식권 재발급 비용이 얼마야?")


def test_matching_folder_names_do_not_identify_a_shared_history(tmp_path, search):
    _finalize(tmp_path, "east", "/tmp/east/Intake", [
        "접수 절차", "냉장 반송 택배 포장 점검 담당자는 물류 조장입니다.",
    ])
    _finalize(tmp_path, "west", "/tmp/west/Intake", [
        "개정 절차", "냉장 반송 택배 포장 점검 담당자를 품질 담당자로 변경했습니다.",
    ], day=8)
    for name in ("", "Intake "):
        answer = search(name + "현재 냉장 반송 택배 포장 점검 담당자는 누구야?")
        assert "물류 조장" in answer and "품질 담당자" in answer


@pytest.mark.parametrize(("prior", "current"), [
    (r"\\?\C:\work\Intake", "C:/Work/Intake"),
    (r"\\server\share\Intake", r"\\?\UNC\SERVER\Share\Intake"),
])
def test_extended_paths_preserve_revisions_for_the_same_checkout(tmp_path, search, prior, current):
    _finalize(tmp_path, "old", prior, ["접수 절차", "냉장 반송 택배 포장 점검 담당자는 물류 조장입니다."])
    _finalize(tmp_path, "new", current, [
        "개정 절차", "냉장 반송 택배 포장 점검 담당자를 품질 담당자로 변경했습니다.",
    ], day=8)
    question = "현재 냉장 반송 택배 포장 점검 담당자는 누구야?"
    answer = search(question)
    assert "물류 조장" not in answer and "품질 담당자" in answer
    assert "물류 조장" in search(question, include_history=True)


def test_number_quoted_in_a_question_does_not_define_another_time_series(tmp_path, search):
    _finalize(tmp_path, "baseline", "/tasks/Shore", [
        "관찰기록과 경보 조건을 알려줘.", "수조 수위 경보는 8분 동안 같은 값이 계속되면 울립니다.",
    ])
    _finalize(tmp_path, "review", "/tasks/Shore", [
        "실증 장비 확인 후 운영 매뉴얼을 검토해줘.", "수조 수위 경보는 수면이 3분 동안 변하지 않으면 울립니다.",
    ], day=7)
    answer = search("관찰기록에는 8분이라고 쓰였는데, 수조 수위 경보의 최종 설정은 몇 분이야?")
    assert "3분" in answer and "8분" not in answer
    assert "8분" in search("수조 수위 경보의 초기 설정은 몇 분이야?", include_history=True)


def test_requester_shift_is_not_a_restriction_on_the_announcement(tmp_path, search):
    _finalize(tmp_path, "morning", "/tasks/Shore", [
        "출입", "방문자 출입 코드 유효 시간을 15분으로 정했습니다.",
    ])
    _finalize(tmp_path, "night", "/tasks/Shore", [
        "밤 근무자가 확인할 수 있게 출입 정보를 공지할게.", "방문자 출입 코드 유효 시간을 9분으로 정정했습니다.",
    ], day=7)
    answer = search("방문자 출입 코드 유효 시간은 몇 분이지?")
    assert "9분" in answer and "15분" not in answer


def test_answers_outrank_indirect_matches_spread_over_unrelated_turns(tmp_path, search):
    _finalize(tmp_path, "policy", "/tasks/Courier", [
        "왜 배송 메모를 관리자에게만 보여줘?", "It could disclose the gate combination to a stranger.",
    ])
    _finalize(tmp_path, "other", "/tasks/Shipping", [
        "관리자 권한 설정해 줘", "관리자 계정을 추가했습니다.",
        "배송 용지 확인", "배송 전표를 인쇄했습니다.",
        "메모 삭제", "메모를 지웠습니다.",
        "안 보이는 원인", "연결이 끊겼기 때문입니다.",
    ], day=8)
    answer = search("배송 메모를 관리자에게만 공개하는 이유가 뭐였지?", limit=1)
    assert "gate combination" in answer


def test_exclusive_recipient_expires_only_after_an_effective_addition(tmp_path, search):
    query = "화물 지연 문자 받는 사람은 누구야? 창고 팀도 수신하는지 궁금해."
    _finalize(tmp_path, "gate", "/work/Terminal", [
        "화물 도착 공지", "화물 지연 문자는 운송사에게만 전송합니다. 웹 화면에는 시각도 표시합니다.",
    ])
    _finalize(tmp_path, "proposed", "/work/Terminal", [
        "검토안", "화물 지연 문자 대상에 창고 팀을 추가했다고 볼 수 없습니다.",
        "다른 통지", "화물 분실 문자 대상에 창고 팀을 추가했습니다.",
    ], day=6)
    assert "운송사에게만" in search(query)
    _finalize(tmp_path, "now", "/work/Terminal", [
        "배포", "화물 지연 문자 대상에 창고 팀을 추가했습니다. 운송사도 계속 받습니다.",
    ], day=7)
    result = search(query)
    assert "창고 팀을 추가" in result and "운송사에게만" not in result
    assert "운송사에게만" in search(query, include_history=True, limit=15)


def test_replacement_is_bound_to_matching_property_not_the_project_or_sibling(tmp_path, search):
    _finalize(tmp_path, "initial", "/work/Publisher", [
        "어떤 저장 방식이야?", "회의 자료 배포의 기본은 PDF 파일입니다.",
    ])
    _finalize(tmp_path, "other", "/work/Publisher", [
        "메모", "회의 자료 보관의 기본을 ZIP으로 바꿨습니다.",
    ], day=6)
    query = "자료 파일을 전송할 거야. 회의 배포 메뉴의 기본값이 지금 뭐야?"
    assert "PDF" in search(query)
    _finalize(tmp_path, "changed", "/work/Publisher", [
        "회의 자료 배포 방식 바뀌었어?", "자료 배포의 기본을 HTML로 변경했습니다.",
    ], day=9)
    answer = search(query)
    assert "HTML" in answer and "PDF" not in answer
    assert "PDF" in search(query, include_history=True, limit=15)


def test_implicit_value_definition_supplies_the_unit_context_only_when_adjacent(tmp_path, search):
    query = "압력을 다시 읽는 건 현재 밸브를 닫고 몇 초 뒤야?"
    _finalize(tmp_path, "original", "/work/Air", [
        "밸브가 닫힌 다음 압력 값", "압력 안정화 대기는 19초로 정했습니다.",
    ])
    _finalize(tmp_path, "replacement", "/work/Air", [
        "새 설정", "실험 결과로 압력 안정화 대기를 31초로 변경했습니다. 이 값은 밸브를 닫은 순간부터 잽니다.",
    ], day=7)
    answer = search(query)
    assert "31초" in answer and "19초" not in answer
    assert "19초" in search(query, include_history=True, limit=15)


def test_long_question_cannot_be_answered_by_repeating_one_shared_label(tmp_path, search):
    _finalize(tmp_path, "other", "/work/Media", [
        "구름마을 로그인 정책을 확인해 줘.", "구름마을 홈페이지의 가입 단계는 두 개입니다.",
        "구름마을 메일 발송 시점은?", "구름마을 가입 즉시 환영 메일을 보냅니다.",
    ])
    assert not search("구름마을 해외 전시회 참가 신청서의 일본어 번역 감수는 어느 업체가 맡았지?")
    assert "구름마을" in search("구름마을")


def test_version_bound_is_distinct_from_a_count_of_versions(tmp_path, search):
    _finalize(tmp_path, "converter", "/work/Import", [
        "사전 변환기가 언제부터 동작해?", "사전 변환기는 패키지 v8부터 사용합니다.",
        "이전 패키지를 얼마나 보관해?", "패키지는 최근 4개 버전을 보관합니다.",
    ])
    assert "v8" in search("패키지 몇 버전부터 사전 변환기가 동작해?")
    answer = search("패키지는 몇 버전이나 보관해?")
    assert "4개 버전" in answer and "v8" not in answer


def test_detailed_question_can_use_an_evaluative_word_beside_the_subject(tmp_path, search):
    _finalize(tmp_path, "report", "/work/Cranes", [
        "정리해 줘.", "방진판 결과는 양호했습니다. 다만 소음이 조금 증가했습니다.",
    ])
    answer = search("시험용 방진판 결과로 어떤 장단점을 설명하면 좋을지 정리할 수 있어?")
    assert "양호" in answer


def test_english_answer_can_inherit_a_translated_request_but_not_another_turn(tmp_path, search):
    _finalize(tmp_path, "manual", "/work/Harbor", [
        "안전띠 작업 절차를 영어로 적어 줘.", "Adjust the belt before starting the lift.",
        "작업 순번도 영어로.", "You will receive an email at noon.",
    ])
    query = "안전띠 작업 순서에서 먼저 조절할 부분은 어느 장치야?"
    answer = search(query)
    assert "Adjust the belt" in answer and "email at noon" not in answer


def test_translation_support_is_specific_to_the_requested_fact(tmp_path, search):
    prompt = "배송 안내서 작업 원칙을 영어로 설명해줘."
    _finalize(tmp_path, "manual", "/work/Harbor", [
        prompt, "Keep the original prices recorded on the date of purchase.",
        prompt, "The parcel must be wrapped in thick paper.",
    ])
    query = "배송 안내서 작업을 마저 할게. 가격 표시에 사용할 원본 기록은 어느 시기에 결정한 값이야?"
    assert "original prices" in search(query, limit=1)


def test_repeated_prompts_and_identical_answers_are_scoped_to_the_right_device(tmp_path, search):
    _finalize(tmp_path, "devices", "/work/Facility", [
        "펌프 점검 지연은 몇 초야?", "점검 지연은 18초입니다.",
        "송풍기 점검 지연은 몇 초야?", "점검 지연은 25초입니다.",
        "펌프 점검 지연은 몇 초야?", "점검 지연은 12초로 변경했습니다.",
        "방화문 점검 지연은 몇 초야?", "점검 지연은 25초입니다.",
    ])
    pump = search("펌프 점검 지연은 현재 몇 초야?")
    assert "12초" in pump and "18초" not in pump and "25초" not in pump
    for name in ("송풍기", "방화문"):
        other = search(f"{name} 점검 지연은 현재 몇 초야?")
        assert "25초" in other and "12초" not in other and "18초" not in other
    assert not search("집진기 점검 지연은 현재 몇 초야?")
    common = search("점검 지연은 현재 몇 초야?")
    assert "12초" in common and "25초" in common and "18초" not in common


def test_same_property_on_different_requests_does_not_imply_reassignment(tmp_path, search):
    _finalize(tmp_path, "belts", "/work/Facility", [
        "검사 컨베이어 설정 확인", "경보 색상은 노란색입니다.",
        "포장 컨베이어 설정 확인", "경보 색상을 빨간색으로 변경했습니다.",
    ])
    inspection = search("현재 검사 컨베이어의 경보 색상 뭐야?")
    assert "노란색" in inspection and "빨간색" not in inspection
    packaging = search("포장 컨베이어 경보 색상 지금 뭐야?")
    assert "빨간색" in packaging and "노란색" not in packaging
    assert not search("납품 컨베이어 경보 색상 지금 뭐야?")
    both = search("컨베이어 경보 색상 지금 뭐야?")
    assert "노란색" in both and "빨간색" in both


@pytest.mark.parametrize("clocks", [
    ["2026-03-05T10:00:00Z"] * 4,
    ["2026-03-05T10:00:00Z", "2026-03-05T10:00:01Z", None, None],
    [None] * 4,
])
def test_explicit_correction_with_tied_or_missing_clock_has_transcript_order(tmp_path, search, clocks):
    _finalize(tmp_path, "belts", "/work/Facility", [
        "검사 컨베이어 설정 확인", "경보 색상은 노란색입니다.",
        "검사 컨베이어 설정 확인", "경보 색상을 빨간색으로 변경했습니다.",
    ], clocks=clocks)
    query = "검사 컨베이어 경보 색상 지금 뭐야?"
    answer = search(query)
    assert "빨간색" in answer and "노란색" not in answer
    assert "노란색" in search(query, include_history=True)


def test_approved_value_followed_by_a_separate_retraction_of_the_rule(tmp_path, search):
    _finalize(tmp_path, "first", "/tasks/Crane", [
        "적재 기록은 언제 보내?", "기중기 적재 기록 발송은 오전 9시로 운영 승인했습니다.",
    ])
    _finalize(tmp_path, "second", "/tasks/Crane", [
        "기중기 적재 기록 발송 확인", "적재 기록은 오후 4시에 보냅니다. 기존 발송 시각은 폐기했습니다.",
    ], day=8)
    current = search("새 기준으로 기중기 적재 기록을 몇 시에 보내?")
    assert "4시" in current and "9시" not in current
    assert "9시" in search("처음에 기중기 적재 기록을 몇 시에 보내기로 했어?")
    assert "9시" in search("기중기 적재 기록을 이제 몇 시에 보내?", include_history=True)


@pytest.mark.parametrize("revision", [
    "별도 노선은 12분이면 도착합니다. 이전 정류장 번호는 폐기했습니다.",
    "야간 순환 버스의 대기 시간은 12분입니다. 이전 대기 기준은 폐기했습니다.",
    "순환 버스의 주차 요금은 12분 단위로 계산합니다. 기존 주차 규정은 폐기했습니다.",
    "순환 버스는 12분마다 승차 인원을 집계합니다. 기존 대기 기준은 폐기하지 않았습니다.",
])
def test_irrelevant_or_negated_retraction_cannot_remove_a_question_specific_rule(tmp_path, search, revision):
    _finalize(tmp_path, "first", "/tasks/Bus", [
        "주간 순환 버스 배차 확인", "주간 순환 버스 대기 시간은 7분으로 확정했습니다.",
    ])
    _finalize(tmp_path, "second", "/tasks/Bus", ["오늘 순환 버스 운행 현황은?", revision], day=9)
    assert "7분" in search("현재 순환 버스 대기 시간은 몇 분으로 잡아?")


def test_explicit_missing_reading_cannot_be_replaced_by_a_sibling_metric(tmp_path, search):
    _finalize(tmp_path, "devices", "/tasks/Relay", [
        "산악 중계기 전원 상태", "산악 중계기 배터리 지속 시간은 미측정입니다. 발전기 점검은 매일 합니다.",
        "산악 중계기 운영비", "산악 중계기 부품 가격은 미확인입니다.",
    ])
    result = search("산악 중계기 배터리는 몇 시간 써?")
    assert "미측정" in result and "부품 가격" not in result


def test_named_status_requires_both_its_request_and_the_right_property(tmp_path, search):
    _finalize(tmp_path, "batteries", "/tasks/Osprey", [
        "부두 태블릿 배터리를 재 봤어?", "신형 부두 태블릿 배터리 지속 시간은 아직 측정하지 않았습니다.",
        "부두 태블릿 배터리를 재 봤어?", "Renard 신형 부두 태블릿 배터리 지속 시간은 아직 확인하지 못했습니다.",
        "배터리 상태?", "신형 부두 태블릿 배터리 지속 시간은 미확인입니다.",
        "부두 태블릿 배터리 확인 부탁해", "신형 부두 태블릿 배터리 충전 비용은 미정입니다.",
        "부두 태블릿 배터리 보고서", "신형 부두 태블릿 배터리 충전 시간은 미측정이 아닙니다.",
    ])
    current = search("Osprey 신형 부두 태블릿 배터리 지속 시간은 몇 시간이야?")
    assert "측정하지 않았습니다" in current
    assert not any(part in current for part in ("Renard", "미확인", "충전"))
    assert not search("Osprey 신형 부두 태블릿 배터리 충전 시간은 몇 시간이야?")


def test_named_unconfirmed_date_needs_specific_event_in_the_request(tmp_path, search):
    _finalize(tmp_path, "early", "/tasks/Osprey", [
        "정밀 냉장 창고 센서 다음 점검일이 언제야?",
        "정밀 냉장 창고 센서 점검일은 아직 정해지지 않았습니다. 결과 보관은 14일입니다.",
    ])
    question = "Osprey 정밀 냉장 창고 센서의 다음 점검 날짜가 며칠로 확정됐어?"
    current = search(question)
    assert "정해지지 않았습니다" in current and "14일" not in current
    _finalize(tmp_path, "confirmed", "/tasks/Osprey", [
        "정밀 냉장 창고 센서 다음 점검일이 언제야?",
        "Osprey 정밀 냉장 창고 센서 점검 날짜는 2026-09-18로 확정됐습니다.",
    ], day=7)
    current = search(question)
    assert "2026-09-18" in current and "정해지지" not in current


def test_separately_located_missing_reading_cannot_inherit_a_size(tmp_path, search):
    _finalize(tmp_path, "missing", "/tasks/Osprey", [
        "Osprey 오프라인 지도 타일 최신 크기를 알려 줘.",
        "Osprey 로비 단말기의 지도 타일은 17 MB입니다. 3층 안내 데스크 단말기는 측정하지 않았습니다.",
    ])
    current = search("Osprey 3층 안내 데스크 단말기 오프라인 지도 타일은 몇 MB야?")
    assert "측정하지 않았습니다" in current and "17 MB" not in current
    assert not search("Osprey 2층 안내 데스크 단말기 오프라인 지도 타일은 몇 MB야?")


@pytest.mark.parametrize("text", [
    "배포 오류 500건 중 몇 건?", "응답을 받은 120대 장비의 비율", "오류가 난 200명 중 몇 명?",
    "실패 응답 301 ms", "응답 123.4초", "error rate after 400 requests", "retry 503 times",
    "요청 오류 로그 256 MB", "status report 2026-05-09", "항목 450, 응답 시간은 몇 초야?",
])
def test_quantities_and_dates_are_not_http_codes(text):
    assert not response_codes(text)


def test_measured_and_unknown_rates_are_bound_to_response_code(tmp_path, search):
    _finalize(tmp_path, "codes", "/tasks/Osprey", [
        "실제 staging 504 오류 비율은 산출됐어?",
        "Osprey 실제 staging의 504 오류 비율은 아직 산출하지 않았습니다. staging 502 오류 비율은 9%입니다.",
        "실제 staging 404 오류 비율은 산출됐어?", "Osprey 실제 staging의 404 오류 비율은 8%입니다.",
        "실제 staging 500 오류 비율은 산출됐어?", "Osprey 실제 staging의 500 오류 비율은 아직 집계하지 않았습니다.",
    ])
    question = "Osprey의 실제 스테이징 {} 오류 비율 몇 퍼센트였지?"
    missing = search(question.format(504))
    assert "산출하지 않았습니다" in missing and "%" not in missing and "500" not in missing
    known = search(question.format(404))
    assert "8%" in known and "9%" not in known and "산출하지" not in known
    assert not search(question.format(503))


def test_current_status_can_change_in_both_directions_only_for_same_series(tmp_path, search):
    question = "Osprey 최신 실제 스테이징 504 오류 비율 몇 퍼센트였지?"
    for day, value in enumerate(("15%입니다.", "아직 산출하지 않았습니다.", "7%입니다."), 5):
        _finalize(tmp_path, f"day{day}", "/tasks/Osprey", [
            "실제 staging 504 오류 비율은 산출됐어?", f"Osprey 실제 staging의 504 오류 비율은 {value}",
        ], day=day)
        current = search(question)
        assert value.rstrip(".") in current
        if day > 5:
            assert "15%" not in current
        if day == 7:
            assert "산출하지" not in current
    assert "15%" in search(question, include_history=True)


def test_kiosk_next_action_needs_the_same_location_device_and_task(tmp_path, search):
    _finalize(tmp_path, "foyer", "/tasks/Transit", [
        "동관 단말 점검을 시작할까?", "단말에서 승차권 발권 후 바코드를 다시 읽어야 합니다.",
        "서관 단말 점검을 시작할까?", "단말에서 승차권 발권 후 담당자에게 메시지를 보내세요.",
        "동관 단말 점검을 시작할까?", "모바일 단말에서 승차권 발권 후 탑승권을 전송하세요.",
        "동관 단말 점검을 시작할까?", "창고 단말의 승차권 발권 후 수수료를 조회해야 합니다.",
        "동관 단말 처리 시간은?", "단말 처리 시간은 20초입니다.",
    ])
    result = search("동관 키오스크 승차권 발권 점검은 어떻게 이어서 해?")
    assert "바코드" in result and all(word not in result for word in ("메시지", "탑승권", "수수료"))
    assert not search("동관 키오스크 처리 시간 몇 초야?")


def test_incident_outweighs_a_later_checklist_for_a_reason_question(tmp_path, search):
    _finalize(tmp_path, "editor", "/tasks/Tools", [
        "번역 파일 버전 기준", "번역을 저장할 때 키를 구분합니다. 동시에 편집하면 번역 결과가 유실되는 문제가 있었습니다.",
    ])
    _finalize(tmp_path, "review", "/tasks/Tools", [
        "검토 진행", "검토 전에는 번역 파일을 편집하고 저장하는 순서대로 확인하세요.",
    ], day=9)
    assert "유실" in search("번역 파일을 편집하는 도구에서 키를 구분해 무슨 문제를 해결했어?", limit=1)


def test_retiring_another_policy_in_the_answer_cannot_hide_the_existing_rule(tmp_path, search):
    _finalize(tmp_path, "docs", "/tasks/Archive", [
        "진행 상황", "검수 성적서 보관 기간은 승인 기준으로 14일입니다.",
    ])
    _finalize(tmp_path, "other", "/tasks/Archive", [
        "진행 상황", "성적서 보관 기간은 30일입니다. 기존 출입 배지 정책은 철회했습니다.",
    ], day=9)
    assert "14일" in search("현재 검수 성적서 보관 기간은 몇 일?")


def test_unknown_with_different_modifiers_cannot_replace_the_answer(tmp_path, search):
    _finalize(tmp_path, "devices", "/tasks/Portal", [
        "입구 스캐너 검수 지연을 확인해.", "2초입니다. 출구 예비 스캐너 검수 지연은 미확인입니다.",
    ])
    result = search("입구 스캐너 검수 지연 시간은 몇 초야?")
    assert "2초" in result and "출구" not in result
    assert "출구" not in search("입구 접수 스캐너 검수 지연 시간은 몇 초야?")


def test_historical_change_day_cannot_be_treated_as_present(tmp_path, search):
    _finalize(tmp_path, "first", "/tasks/Archive", [
        "검수 이력", "3월 5일에 검수 성적서 보관 기간은 14일로 확정했습니다.",
    ])
    _finalize(tmp_path, "revision", "/tasks/Archive", [
        "보관 기준", "검수 성적서 보관 기간은 7일로 정정했습니다.",
    ], day=9)
    assert "14일" in search("3월 5일 정책 변경 후 당일 검수 성적서 보관 기간은 몇 일?", limit=1)
    assert "7일" in search("3월 5일 정책 변경 후 최신 검수 성적서 보관 기간은 몇 일?", limit=1)


@pytest.mark.parametrize("other_clock", ["2026-03-05T10:00:01Z", None])
def test_session_dates_do_not_prove_the_order_of_claims_across_transcripts(tmp_path, search, other_clock):
    _finalize(tmp_path, "first", "/work/Facility", ["검사 컨베이어 설정 확인", "경보 색상은 노란색입니다."])
    _finalize(tmp_path, "second", "/work/Facility", [
        "검사 컨베이어 설정 확인", "경보 색상을 빨간색으로 변경했습니다.",
    ], day=6, clocks=[other_clock, other_clock], ended_at="2026-03-06T11:00:00Z")
    answer = search("검사 컨베이어 경보 색상 지금 뭐야?")
    assert "빨간색" in answer and "노란색" in answer


@pytest.mark.parametrize(("query", "prior", "change", "obsolete", "active"), [
    (
        "Zephyr v2.1.4 스테이징 재시도 retry 설정 값은? 초기에 말한 숫자가 기억나서 확인하려고.",
        "스테이징 배포에는 retry_delay=24s를 사용합니다.",
        "스테이징 24초는 폐기했습니다. 스테이징 v2.1.4에 retry_delay=51s를 적용했습니다.",
        "retry_delay=24s", "retry_delay=51s",
    ),
    (
        "Zephyr 회의 녹음 원본 보관 규격에서 음성 원본 보존이 허용돼?",
        "회의 녹음 원본 장기 보존을 허용하기로 했습니다.",
        "4월 1일의 회의 녹음 원본 보존 결정을 철회했습니다. 회의 녹음 규격은 음성 원본 보관을 금지합니다.",
        "장기 보존", "금지합니다",
    ),
    (
        "Zephyr 공유 개발 PC 2.4.1의 기본 주소는 뭐였지?",
        "공유 개발 PC 프로필 기본 주소를 10.0.1.7:8855로 정했습니다.",
        "개발 PC 프로필의 주소 결정을 취소했습니다. 2.4.1 공유 개발 PC 기본값을 127.0.0.1:8855로 바꿨습니다. "
        "나머지는 웹 브라우저로 확인했습니다.",
        "10.0.1.7", "127.0.0.1",
    ),
    (
        "Zephyr 5월 개정 TSV의 부서 코드는 아직 그대로 유지해?",
        "main-dept TSV 부서 코드 dept_key 누락은 초기화 대상입니다.",
        "main-dept TSV 부서 코드 초기화 규칙을 철회했습니다. 5월 개정 규격은 dept_key 누락 시 기존 코드를 유지합니다.",
        "초기화 대상", "기존 코드를 유지",
    ),
])
def test_retraction_and_the_adjacent_replacement_share_a_property(tmp_path, search, query, prior, change, obsolete, active):
    _finalize(tmp_path, "old", "/work/Zephyr", ["검토 결과", prior])
    _finalize(tmp_path, "new", "/work/Zephyr", ["개정 내용", change], day=7)
    result = search(query)
    assert active in result and obsolete not in result
    assert obsolete in search(query, include_history=True)


@pytest.mark.parametrize(("query", "revoked", "replacement"), [
    ("v2.1.4 retry 설정 값은?", "스테이징 24초는 폐기했습니다.", "v2.1.5 retry_delay=31s를 적용했습니다."),
    ("v2.1.4 초기 retry 설정 값은?", "스테이징 24초는 폐기했습니다.", "v2.1.4 retry_delay=31s를 적용했습니다."),
    ("retry 설정 값은?", "운영 환경 24초는 폐기했습니다.", "운영 환경 retry_delay=31s를 적용했습니다."),
    ("retry 설정 값은?", "스테이징 25초는 폐기했습니다.", "스테이징 retry_delay=31s를 적용했습니다."),
    ("retry 설정 값은?", "스테이징 24밀리초는 폐기했습니다.", "스테이징 retry_delay=31s를 적용했습니다."),
    ("retry 설정 값은?", "스테이징 24초는 폐기했습니다.", "스테이징 retry_limit=31s를 적용했습니다."),
    ("retry 설정 값은?", "스테이징 24초는 폐기할 예정입니다.", "스테이징 retry_delay=31s를 적용합니다."),
    ("retry 설정 값은?", "스테이징 24초는 폐기했습니다.", "스테이징 retry_delay=31s를 적용합니다만 미확정입니다."),
])
def test_adjacent_rule_does_not_erase_other_settings(query, revoked, replacement):
    from agent_context_substrate.knowledge_relevance import KnowledgeQuery
    from agent_context_substrate.task_evidence import Observation

    parsed = KnowledgeQuery.parse(query)
    earlier = Observation(0, "스테이징 배포에는 retry_delay=24s를 사용합니다.", "", 1, "s", "")
    later = Observation(1, f"{revoked} {replacement}", "", 2, "s", "")
    assert not parsed.superseded([earlier, later])


def test_count_of_other_task_and_its_configuration_do_not_answer_observed_count(tmp_path, search):
    query = "산들 지난달 주문 반품 창고 접수 실패가 실제 몇 건이었는지 확인해 줘."
    _finalize(tmp_path, "rules", "/work/Warehouse", [
        "월말 인수", "산들 창고의 주문 반품 시험 계획은 700건입니다.",
        "지난달 실적", "산들 재고 실사 결과는 80건입니다.",
        "실행 예시", "창고 반품을 재현하려면 작업 두 건을 넣으면 됩니다.",
    ])
    assert not search(query)
    _finalize(tmp_path, "measure", "/work/Warehouse", [
        "지난달 산들 창고 반품 접수 실패 결과 알려 줘.", "실측 결과는 13건입니다.",
    ], day=8)
    evidence = search(query)
    assert "13건" in evidence and all(value not in evidence for value in ("두 건", "700건", "80건"))


def test_platform_and_execution_role_are_not_a_different_project(tmp_path, search):
    _finalize(tmp_path, "instructions", "/work/reportpack", [
        "검사 절차", "Linux CI는 verify_data 명령으로 데이터를 확인합니다.",
        "인수 절차", "Windows VM은 결과 파일 results.json을 확인합니다.",
        "외부 도구", "Linux Foundation CI는 인수 파일 외부결과를 검사합니다.",
        "다른 제품", "Windows Forge는 인수 파일 별도결과를 검사합니다.",
        "Acme CI는 어떤 절차야?", "Linux CI는 other_data 명령으로 데이터를 확인합니다.",
    ])
    evidence = search("reportpack의 인수 절차에서 Linux CI 검사 명령이랑 Windows VM에서 확인할 파일이 뭐야?")
    assert "verify_data" in evidence and "results.json" in evidence
    assert not any(word in evidence for word in ("외부결과", "별도결과", "other_data"))


@pytest.mark.parametrize(("query", "previous", "prompt", "subsequent", "superseded"), [
    ("retry_delay 설정 값은?", "Atlas 풀 retry_delay=24s를 채택했습니다.", "수정 결과",
     "Harbor 풀 24초는 폐기했습니다. Harbor 풀 retry_delay=51s를 적용했습니다.", False),
    ("retry_delay 및 drain_timeout 설정 값은?", "retry_delay=24s입니다. drain_timeout=63s입니다.", "수정 결과",
     "24초는 폐기했습니다. retry_delay=51s를 적용했습니다.", False),
    ("지난달 스테이징 v1.7.0 retry_delay 설정 값은?", "스테이징 retry_delay=24s입니다.", "수정 결과",
     "스테이징 24초는 폐기했습니다. 이번 달 스테이징 v1.7.0 retry_delay=51s를 적용했습니다.", False),
    ("v2.0.0 스테이징 retry_delay 설정 값은?", "스테이징 retry_delay=24s입니다.", "v2.0.0 수정 결과",
     "스테이징 24초는 폐기했습니다. 스테이징 retry_delay=51s를 적용했습니다.", True),
])
def test_decision_preserves_other_owner_period_or_field(query, previous, prompt, subsequent, superseded):
    from agent_context_substrate.knowledge_relevance import KnowledgeQuery
    from agent_context_substrate.task_evidence import Observation

    earlier = Observation(0, previous, "", 1, "source", "")
    later = Observation(1, subsequent, prompt, 2, "source", "")
    assert KnowledgeQuery.parse(query).superseded([earlier, later]) == ({0} if superseded else set())


@pytest.mark.parametrize(("question", "prompt", "wrong", "correct"), [
    ("샘플의 표면 갈라짐이 실제 몇 건이었어?", "샘플 표면 갈라짐과 외부 충격을 기록해줘.",
     "외부 충격은 13건입니다.", "표면 갈라짐은 4건입니다."),
    ("냉장 검체 오염이 실제 몇 건이었어?", "냉장 검체 오염과 봉인 파손을 확인해줘.",
     "냉장 검체 봉인 파손 17건입니다.", "냉장 검체 오염 4건입니다."),
    ("지난달 주문 누락이 실제 몇 건이었어?", "지난달 주문 누락을 확인해줘.",
     "이번 달 주문 누락 47건입니다.", "총 4건입니다."),
    ("지난주 주문 취소가 실제 몇 건이었어?", "주문 취소와 반품은?",
     "17건의 반품이 있었습니다.", "주문 취소는 4건입니다."),
])
def test_count_must_belong_to_the_event_and_period(question, prompt, wrong, correct):
    from agent_context_substrate.knowledge_relevance import KnowledgeQuery

    parsed = KnowledgeQuery.parse(question)
    assert not parsed.focus(wrong, title=prompt, request=prompt)
    assert "4건" in parsed.focus(correct, title=prompt, request=prompt)


def test_validation_lookup_can_follow_a_field_synonym_to_its_own_code(tmp_path, search):
    _finalize(tmp_path, "schema", "/work/Inputs", [
        "주문 신고서 형식 검증에서 거절된 항목은 어디에 남겨?",
        "검증을 통과하지 못한 주문 신고서는 거절 목록의 field_code 열을 확인합니다.",
    ])
    _finalize(tmp_path, "codes", "/work/Inputs", [
        "검증 실패 시 거절 코드가 있는데 어느 것이 상품 단가 오류야?",
        "음수 단가는 NEGATIVE_RATE로 기록합니다.",
    ], day=6)
    _finalize(tmp_path, "unrelated", "/work/Inputs", [
        "검증 실패 시 보고서에 수량 코드가 나오는데 설명해줘.",
        "음수 수량은 NEGATIVE_QUANTITY로 기록합니다.",
    ], day=7)
    result = search("주문 신고서 가격 검증에 실패한 행은 거절 목록 어느 컬럼의 어떤 값으로 확인해?")
    assert "field_code" in result and "NEGATIVE_RATE" in result
    assert "NEGATIVE_QUANTITY" not in result


@pytest.mark.parametrize(("prompt", "body"), [
    ("검증에 실패한 단가의 코드가 뭐야?", "오류이면 CUSTOMER_INVALID입니다. 단가를 확인하세요."),
    ("검증에 실패한 제품의 코드가 뭐야?", "단가 오류이면 NEGATIVE_RATE입니다."),
    ("단가 계산 예제를 줄래?", "단가를 NEGATIVE_RATE로 표시합니다."),
    ("검증에 실패한 단가의 코드가 뭐야?", "단가는 별도 표시합니다."),
])
def test_column_value_support_requires_a_code_attributed_by_both_sides(prompt, body):
    from agent_context_substrate.knowledge_relevance import KnowledgeQuery

    k = KnowledgeQuery.parse("가격 검증에 실패한 경우 거절 목록의 원인 필드는 무슨 값이야?")
    assert k.indirect_support(body, prompt) == 0


def test_previous_incident_explains_a_named_project_decision(tmp_path, search):
    _finalize(tmp_path, "incident", "/work/hazelnet", [
        "서비스 연동 규칙은 왜 정했어?",
        "업데이트 중 gateway 상태를 읽으면 worker까지 중단된 이력이 있어 두 검사를 분리했습니다.",
    ])
    _finalize(tmp_path, "other", "/work/hazelnet", [
        "상태 검사 파일",
        "gateway 상태 검사의 로그는 worker 폴더에 있습니다.",
    ], day=7)
    evidence = search("hazelnet에서 worker와 gateway 상태 검사를 분리한 근거가 뭐야?", limit=1)
    assert "중단된 이력" in evidence


def _setting(value, name="Osprey worker retry limit"):
    return [f"Set the {name} to {value}.", f"{name} was set to {value}."]


def test_confirmed_reassignment_beats_older_hit_without_word_correction(tmp_path, search):
    _finalize(tmp_path, "previous", "/work/Osprey", _setting(4), day=4)
    _finalize(tmp_path, "active", "/work/Osprey", _setting(1), day=7)
    for q in ("What is the current Osprey worker retry limit?", "Osprey worker retry limit"):
        answer = search(q)
        assert "to 1" in answer and "to 4" not in answer
        assert "to 4" in search(q, include_history=True)
    assert "to 4" in search("What was the previous Osprey worker retry limit?")
    _finalize(tmp_path, "restore", "/work/Osprey", _setting(4), day=8)
    answer = search("What is the current Osprey worker retry limit?")
    assert "to 4" in answer and "to 1" not in answer


def test_current_setting_needs_the_requested_device_even_if_another_changed_later(tmp_path, search):
    _finalize(tmp_path, "collector", "/work/Osprey", [
        "Osprey 수집기 연결 재시도 한도를 4회로 설정해 주세요.", "Osprey 수집기 연결 재시도 한도를 4회로 설정했습니다.",
    ])
    _finalize(tmp_path, "publisher", "/work/Osprey", [
        "Osprey 게시기 연결 재시도 한도를 1회로 설정해 주세요.", "Osprey 게시기 연결 재시도 한도를 1회로 설정했습니다.",
    ], day=7)
    answer = search("Osprey 수집기 연결 재시도 한도 현재 값은?")
    assert "4회" in answer and "1회" not in answer
    both = search("Osprey 연결 재시도 한도 현재 값은?")
    assert "4회" in both and "1회" in both


def test_independent_workspace_assignments_with_identical_labels_do_not_conflict(tmp_path, search):
    _finalize(tmp_path, "east", "/work/east/Osprey", _setting(4))
    _finalize(tmp_path, "west", "/work/west/Osprey", _setting(1), day=7)
    answer = search("What is the current Osprey worker retry limit?")
    assert "to 4" in answer and "to 1" in answer


def test_equal_timestamps_only_order_settings_within_one_transcript(tmp_path, search):
    same_time = ["2026-03-05T12:00:00Z"] * 2
    _finalize(tmp_path, "east", "/work/Osprey", [*_setting(4), *_setting(1)], clocks=same_time * 2)
    _finalize(tmp_path, "west", "/work/Osprey", _setting(7), clocks=same_time)
    answer = search("What is the current Osprey worker retry limit?")
    assert "to 1" in answer and "to 7" in answer and "to 4" not in answer
    assert "to 4" in search("What is the current Osprey worker retry limit?", include_history=True)


@pytest.mark.parametrize("message", [
    "I could not set the Osprey worker retry limit to 1.",
    "Osprey worker retry limit was set to 1. The change was rolled back.",
])
def test_unapplied_setting_is_not_the_current_value(tmp_path, search, message):
    _finalize(tmp_path, "applied", "/work/Osprey", _setting(4))
    _finalize(tmp_path, "failed", "/work/Osprey", [_setting(1)[0], message], day=9)
    query = "What is the current Osprey worker retry limit?"
    assert "to 4" in search(query, limit=1)
    assert "to 1" in search(query, include_history=True)


def test_assignment_rollback_remains_attached_to_a_focused_quantity(tmp_path, search):
    name = "production retry delay"
    _finalize(tmp_path, "applied", "/work/Osprey", _setting("80 ms", name))
    question, result = _setting("120 ms", name)
    _finalize(tmp_path, "failed", "/work/Osprey", [question, result + " The update failed."], day=9)
    for q in ("What is the production retry delay in milliseconds?",
              "What is the current production retry delay in milliseconds?"):
        answer = search(q)
        assert "80 ms" in answer and "120 ms" not in answer
        history = search(q, include_history=True)
        assert "120 ms. The update failed." in history


def test_current_settings_for_distinct_routes_must_not_be_combined(tmp_path, search):
    _finalize(tmp_path, "routes", "/work/Osprey", [
        "Set the retry delay to 80 ms for route-a.", "The retry delay was set to 80 ms for route-a.",
        "Set the retry delay to 120 ms for route-b.", "The retry delay was set to 120 ms for route-b.",
    ])
    common = search("What is the current retry delay in milliseconds?")
    assert "80 ms" in common and "120 ms" in common
    specific = search("What is the current route-a retry delay in milliseconds?")
    assert "80 ms" in specific and "120 ms" not in specific
    assert not search("What is the current route-c retry delay in milliseconds?")


def test_failed_change_only_answers_for_its_own_setting_target(tmp_path, search):
    _finalize(tmp_path, "applied", "/work/Osprey", [
        "Set the retry delay to 80 ms for route-a.", "The retry delay was set to 80 ms for route-a.",
    ])
    _finalize(tmp_path, "rejected", "/work/Osprey", [
        "Set the retry delay to 120 ms for route-b.", "The retry delay was set to 120 ms for route-b. The update failed.",
    ], day=7)
    actual = search("What is the current route-a retry delay in milliseconds?")
    assert "80 ms" in actual and "120 ms" not in actual
    attempt = search("What is the current route-b retry delay in milliseconds?")
    assert "120 ms for route-b. The update failed." in attempt and "80 ms" not in attempt


@pytest.mark.parametrize("question,turns", [
    ("What is the current rollback timeout in milliseconds?", [
        "Set the rollback timeout to 80 ms.", "The rollback timeout was set to 80 ms.",
        "Set the rollback timeout to 120 ms.", "The rollback timeout was set to 120 ms. Verified the setting.",
    ]),
    ("현재 실패 처리 지연은 몇 ms야?", [
        "실패 처리 지연을 80 ms로 설정해 주세요.", "실패 처리 지연을 80 ms로 설정했습니다.",
        "실패 처리 지연을 120 ms로 설정해 주세요.", "실패 처리 지연을 120 ms로 설정했습니다.",
    ]),
])
def test_failure_in_setting_name_does_not_request_assignment_history(tmp_path, search, question, turns):
    _finalize(tmp_path, "settings", "/work/Osprey", turns)
    answer = search(question)
    assert "120 ms" in answer and "80 ms" not in answer


def test_confirmed_switch_prevents_mixing_two_devices_in_one_session(tmp_path, search):
    _finalize(tmp_path, "switch", "/work/Osprey", [
        "Work on the north gateway.", "North gateway selected.",
        *_setting("80 ms", "production retry delay"),
        "Switch to the south gateway.", "South gateway selected.",
        *_setting("120 ms", "production retry delay"),
    ])
    for target, expected, other in (("north", "80 ms", "120 ms"), ("south", "120 ms", "80 ms")):
        result = search(f"What is the {target} gateway production retry delay in milliseconds?")
        assert expected in result and other not in result
    answer = search("What is the current production retry delay in milliseconds?")
    assert "80 ms" in answer and "120 ms" in answer


def test_korean_device_switch_scopes_the_next_setting(tmp_path, search):
    _finalize(tmp_path, "switch", "/work/Osprey", [
        "북쪽 게이트웨이로 전환해 주세요.", "북쪽 게이트웨이로 전환했습니다.",
        "운영 재시도 지연을 80 ms로 설정해 주세요.", "운영 재시도 지연을 80 ms로 설정했습니다.",
        "남쪽 게이트웨이를 선택해 주세요.", "남쪽 게이트웨이를 선택했습니다.",
        "운영 재시도 지연을 120 ms로 설정해 주세요.", "운영 재시도 지연을 120 ms로 설정했습니다.",
    ])
    answer = search("북쪽 게이트웨이 운영 재시도 지연은 몇 ms야?")
    assert "80 ms" in answer and "120 ms" not in answer
    assert "120 ms" in search("남쪽 게이트웨이 운영 재시도 지연은 몇 ms야?")


def test_setting_history_preserved_across_a_change_in_scope_word_order(tmp_path, search):
    _finalize(tmp_path, "settings", "/work/Osprey", [
        "Set the retry delay to 80 ms in production.", "The retry delay in production was set to 80 ms.",
        "Set the retry delay to 120 ms in production.", "The retry delay in production was set to 120 ms.",
    ])
    current = search("What is the current production retry delay in milliseconds?")
    assert "120 ms" in current and "80 ms" not in current
    both = search("Show both recorded production retry delay values in ms")
    assert "80 ms" in both and "120 ms" in both


def test_order_conflicting_with_message_times_keeps_both_setting_reports(tmp_path, search):
    _finalize(tmp_path, "conflict", "/work/Osprey", [
        *_setting("80 ms", "production retry delay"), *_setting("120 ms", "production retry delay"),
    ], clocks=[f"2026-03-05T12:00:0{i}Z" for i in (3, 4, 1, 2)])
    both = search("What is the current production retry delay in milliseconds?")
    assert "80 ms" in both and "120 ms" in both
