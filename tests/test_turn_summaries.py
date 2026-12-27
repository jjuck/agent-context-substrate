import json

import pytest

from agent_context_substrate.finalize_artifacts import FinalizeArtifactOptions, build_finalize_artifacts
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit, search_knowledge
from agent_context_substrate.retrieval_scoring import temporal_preference
from agent_context_substrate.search_index import rebuild_search_index
from agent_context_substrate.session_bundle import SessionBundle, SessionMessage as Message
from agent_context_substrate.turn_summaries import summarize_turns


def finalize(roots, name, messages):
    paths = HarnessPaths(**roots)
    paths.ensure_project_dirs()
    return build_finalize_artifacts(
        session_bundle=SessionBundle(session_id=name, messages=messages, source="codex", title=name),
        raw_export_path=paths.exports_dir / "raw" / f"{name}.json",
        paths=paths,
        options=FinalizeArtifactOptions(
            session_id=name, packet_id=name, macro_context="release", summary_mode="heuristic",
        ),
    )


def test_selected_evidence_retains_constraints_labels_and_choices():
    reply = '<send_user_message_question_reply>[{"question":"지역","answer":"서울만"}]</send_user_message_question_reply>'
    messages = [
        Message(1, "user", "이전 절차"),
        Message(2, "user", reply, {"authenticated_user_reply": True}),
        Message(3, "assistant", "예상치 999", {"phase": "commentary"}),
        Message(4, "tool", "private dump"),
        Message(5, "assistant", "## 단계 23\n승인 없이는 활성화 불가.\n| 명령 | 결과 |\n|---|---|\n"
                "| ~restore~ | 복구 완료 |\n~~~\nprivate script\n~~~\n"
                + "\n".join(f"항목 {i} 검사 결과를 기록했습니다." for i in range(120))),
    ]
    turn, = summarize_turns(SessionBundle("one", messages), "sample")
    assert turn.message_ids == [1, 2, 5]
    assert "서울만" in turn.summary and "활성화 불가" in turn.summary
    assert "명령 | 결과" in turn.summary and "단계 23" in turn.summary and "restore" in turn.summary
    assert "999" not in turn.summary and "private" not in turn.summary
    assert "119" in turn.summary and len(turn.summary) <= 1800


def test_a_long_qualified_policy_is_retained_intact_and_still_sanitized():
    policy = ("The following paths may be used only if " + ", ".join(f"zone {i}" for i in range(90))
              + " remain local and the supervisor has approved access.")
    messages = [Message(1, "user", "Confirm the zone rules"),
                Message(2, "assistant", "## Access\n" + policy + "\napi_key=secretvalue1234567890")]
    turn, = summarize_turns(SessionBundle("long", messages), "rules")
    assert "Access — " + policy in turn.summary and "secretvalue" not in turn.summary
    assert turn.message_ids == [1, 2] and len(turn.summary) <= 1800


def test_oversized_condition_never_becomes_an_unqualified_permission():
    messages = [
        Message(1, "user", "Review hotfix"),
        Message(2, "assistant", "Release is allowed for " + ("internal builds, " * 150) + "only with approval.\n"
                "Release remains blocked."),
    ]
    turn, = summarize_turns(SessionBundle("long", messages), "rules")
    assert "Release is allowed" not in turn.summary and "remains blocked" in turn.summary


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_search_opens_only_latest_matching_turn_and_rejects_stale_hit(tmp_path, backend):
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    result = finalize(roots, "demo", [
        Message(1, "user", "검사 요청"),
        Message(2, "assistant", "시료 처리량 42개. 이전측정.", {"timestamp": "2026-01-02T09:00:00+09:00"}),
        Message(3, "user", "재검사 요청"),
        Message(4, "assistant", "시료 처리량 58개.", {"timestamp": "2026-01-02T00:15:00Z"}),
    ])
    if backend == "hybrid":
        rebuild_search_index(**roots)
    hits = search_knowledge("최신 시료 처리량", backend=backend, **roots)
    detail = expand_hit(hits[0].hit_id, **roots)
    assert "58개" in detail.content and "42개" not in detail.content
    assert detail.metadata["evidence_message_ids"] == [3, 4]
    assert detail.metadata["ended_at"] == "2026-01-02T00:15:00Z"
    older = search_knowledge("시료 처리량 이전측정", backend=backend, **roots)
    assert "42개" in older[0].snippet
    data = json.loads(result.packet_json_path.read_text(encoding="utf-8"))
    data["turn_summaries"][-1]["summary"] = "unrelated"
    result.packet_json_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        expand_hit(hits[0].hit_id, **roots)


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_generated_identity_is_not_evidence_but_an_explicit_packet_lookup_still_works(tmp_path, backend):
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    result = finalize(roots, "bramble-archival", [
        Message(1, "user", "대시보드 검토"), Message(2, "assistant", "통계 화면 준비 완료"),
    ])
    data = json.loads(result.packet_json_path.read_bytes())
    data["task_title"] = "일일 점검"
    data["macro_context"] = "Recover Codex thread bramble-archival without replaying the full raw transcript."
    data["unit_summaries"] = []
    data["micro_summaries"] = []
    result.packet_json_path.write_text(json.dumps(data), encoding="utf-8")
    if backend == "hybrid":
        rebuild_search_index(**roots)
    assert not search_knowledge("Bramble 백업 정책은?", backend=backend, **roots)
    assert search_knowledge("bramble-archival", backend=backend, **roots)[0].source_type == "packet"


@pytest.mark.parametrize("backend", ["lexical", "hybrid"])
def test_prompt_and_generated_title_do_not_displace_a_turn_or_a_unique_older_fact(tmp_path, backend):
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    result = finalize(roots, "checkpoint", [
        Message(1, "user", "검수 명령은 어떻게 써?"),
        Message(2, "assistant", "검수 명령은 report --check 입니다."),
    ])
    packet = json.loads(result.packet_json_path.read_bytes())
    packet["task_title"] = "내부 대장"
    packet["unit_summaries"] = []
    micro = packet["micro_summaries"][0]
    micro.update(summary="Request: 내부 대장 설정을 봐 줘. Then: 검수 명령 확인",
                 why_it_matters="Preserves 4 conversational messages from 내부 대장 for later retrieval.",
                 request="검수 명령", outcome="검수 명령은 report --check 입니다.")

    def lookup():
        result.packet_json_path.write_text(json.dumps(packet), encoding="utf-8")
        if backend == "hybrid":
            rebuild_search_index(**roots)
        return search_knowledge("내부 대장 설정과 검수 명령 확인", backend=backend, **roots)

    initial = lookup()
    assert initial and all(hit.turn_order for hit in initial)
    micro["outcome"] = "내부 대장 설정은 register --readonly 입니다."
    assert any("register --readonly" in hit.snippet for hit in lookup())


def test_correction_and_provenance_not_searchable_as_values(tmp_path):
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    result = finalize(roots, "sample", [
        Message(1, "user", "승인 범위"), Message(2, "assistant", "북부"),
        Message(3, "user", "정정, 남부만"), Message(45238, "assistant", "남부만 허용"),
    ])
    turn, = result.packet.turn_summaries
    assert "북부" not in turn.summary
    assert not any(hit.turn_order for hit in search_knowledge("45238", **roots))
    assert temporal_preference("가장 최근 비교 결과") == 1
    assert temporal_preference("이전 결과와 최신 결과 비교") == -1


@pytest.mark.parametrize(("query", "value"), [
    ("Atlas 지연은 몇 ms였지?", "28 ms"),
    ("Atlas 비용은 몇 달러?", "$10"),
    ("Atlas 복구 성공은 몇 건 중 몇 건?", "15건 중 12건"),
])
def test_measurement_needs_same_subject_and_units(tmp_path, query, value):
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    finalize(roots, "old", [
        Message(1, "user", "대상 상태"),
        Message(2, "assistant", f"Atlas 지연 비용 복구 성공 미측정. Orion 지연 비용 복구 성공 {value}."),
    ])
    assert not search_knowledge(query, **roots)
    finalize(roots, "new", [
        Message(1, "user", "측정 결과"),
        Message(2, "assistant", f"Atlas 지연 비용 복구 성공 {value}."),
    ])
    assert value in search_knowledge(query, **roots)[0].snippet


def test_distinguishes_latency_percentiles_and_calendar_dates(tmp_path):
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    finalize(roots, "measure", [
        Message(1, "user", "검사 결과"),
        Message(2, "assistant", "Atlas 지연 p50 20ms. Atlas 복구 성공 2026/03/12."),
    ])
    assert not search_knowledge("Atlas 지연 95백분위 몇 ms?", **roots)
    assert not search_knowledge("Atlas 복구 성공 몇 건 중 몇 건?", **roots)
    assert "20ms" in search_knowledge("Atlas 지연 50백분위 몇 ms?", **roots)[0].snippet


def test_source_clock_beats_import_order_and_retains_historical_results(tmp_path):
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    for name, time, value in [
        ("zulu", "2026-03-01T04:00:00Z", 68),
        ("alpha", "2026-03-01T12:00:00+09:00", 54),
    ]:
        finalize(roots, name, [
            Message(1, "user", "측정 요청"),
            Message(2, "assistant", f"시료 처리량 {value}개.", {"timestamp": time}),
        ])
    hits = search_knowledge("시료 처리량", **roots)
    assert "68개" in hits[0].snippet
    historical = search_knowledge("시료 처리량", include_history=True, limit=20, **roots)
    assert any("54개" in h.snippet for h in historical)


def test_bounded_turns_and_masking():
    messages = []
    for i in range(51):
        messages.extend([
            Message(i * 2 + 1, "user", f"작업 번호 {i}"),
            Message(i * 2 + 2, "assistant", "결과 파일 /home/dev/private/report.txt\napi_key=secretvalue1234567890"),
        ])
    turns = summarize_turns(SessionBundle("one", messages), "sample")
    assert len(turns) == 48 and turns[-1].request.endswith("50")
    assert "/home/dev" not in turns[-1].summary and "secretvalue" not in turns[-1].summary


def test_migration_action_and_english_compare_do_not_confuse_temporal_intent():
    assert temporal_preference("프로젝트 이전 과정에서 권한 문제가 있으면 전환을 막아야 해?") == 0
    assert temporal_preference("프로젝트 이전 버전의 설정") == -1
    assert temporal_preference("Compare before and after") == -1
    assert temporal_preference("Which comparison did we leave open before checking the switch?") == 1
    assert temporal_preference("What was still pending before the migration?") == -1
    assert temporal_preference("Before we resume, what loose ends are there?") == 1
    assert temporal_preference("Which loose ends did we have before we resumed testing?") == -1
    assert temporal_preference("Which previous comparison did we leave open before testing?") == -1
    assert temporal_preference("Compare sandbox and production") == -1
    assert temporal_preference("Will previous bookmarks still work after the upgrade?") == 1
    assert temporal_preference("버전을 바꾼 뒤에 예전 인용 링크가 그대로 열려?") == 1
    assert temporal_preference("변경 전에는 예전 주소가 그대로 열렸어?") == -1
    assert temporal_preference("2024년 당시에도 기존 토큰이 그대로 유효했어?") == -1


@pytest.mark.parametrize("mode", ["knowledge", "conversation"])
@pytest.mark.parametrize(("question", "older", "later", "expected"), [
    (
        "버전을 바꾼 뒤 예전 인용 링크가 그대로 열려?",
        "예전 인용 링크가 문서에 있습니다. 버전을 바꾼 뒤에도 업로드 저장 위치는 유지됩니다.",
        "업그레이드 점검에서 인용 링크가 보존됨을 확인했습니다.",
        "보존됨",
    ),
    (
        "Which clock determines the most recent invoice?",
        "Most recent invoice results show a shorter processing time.",
        "The invoice event timestamp determines display order.",
        "event timestamp",
    ),
    (
        "새 장치 배포 통계는 어떤 단위로 나눴어?",
        "장치 배포 통계와 단위 테스트를 검토했습니다.",
        "장치 통계는 공장별로 묶었습니다.",
        "공장별로",
    ),
])
def test_follow_up_needs_the_relation_in_the_same_statement(tmp_path, mode, question, older, later, expected):
    from agent_context_substrate.ledger import SessionLedger
    from agent_context_substrate.search_index import fts5_trigram_available

    if mode == "conversation" and not fts5_trigram_available():
        pytest.skip("requires FTS5 trigram")
    roots = dict(project_root=tmp_path, wiki_root=tmp_path / "wiki")
    messages = [
        Message(1, "user", "Initial review"), Message(2, "assistant", older, {"timestamp": "2026-03-01T20:00:00Z"}),
        Message(3, "user", "Follow-up"), Message(4, "assistant", later, {"timestamp": "2026-03-02T08:00:00Z"}),
    ]
    finalize(roots, "review", messages)
    raw = tmp_path / "data/exports/raw/review.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(json.dumps(SessionBundle("review", messages, source="codex").to_raw_bundle()), encoding="utf-8")
    SessionLedger(tmp_path / "data/index/session_ledger.json").mark_completed(
        session_id="review", pipeline="session_finalize", artifact_paths={"raw_export_path": str(raw)},
    )
    hits = search_knowledge(question, mode=mode, **roots)
    assert hits and expected in hits[0].snippet
