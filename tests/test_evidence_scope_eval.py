"""A scope evaluation over finalized synthetic histories, shared by both search modes."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import json
import sqlite3

import pytest

from agent_context_substrate.codex_integration import run_codex_thread_finalize_pipeline
from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.search_index import fts5_trigram_available, rebuild_search_index


@dataclass(frozen=True)
class Query:
    text: str
    supports: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()


QUERIES = (
    Query("What is the current Lumen log flush p95 on desktop?", ("61 ms",), ("19 ms", "27 ms")),
    Query("What is the current Lumen log flush p95 on the CLI?", ("27 ms",), ("61 ms", "19 ms")),
    Query("What was the original Lumen log flush p95 on the CLI?", ("19 ms",), ("61 ms",)),
    Query("Compare the Lumen log flush p95 on CLI and desktop", ("27 ms", "61 ms"), ("19 ms",)),
    Query("Kepler 디스패처 운영 타임아웃은 현재 몇 초야?", ("31초",), ("12초", "44초")),
    Query("Kepler 디스패처 스테이징 타임아웃은 몇 초야?", ("12초",), ("31초", "44초")),
    Query("Kepler 디스패처 운영 타임아웃 초기 값은?", ("44초",), ("12초",)),
    Query("Kepler 디스패처 운영 타임아웃 이전 값과 최신 값 비교", ("44초", "31초"), ("12초",)),
    Query("Kepler 디스패처 운영 p99 지연은 몇 ms야?", conflicts=("76 ms",)),
    Query("What was the Lumen desktop log flush throughput in events per second?", conflicts=("230 events/s",)),
)


SESSIONS = (
    ("rollout-notes", "2026-05-02", "Lumen CLI rollout", (
        ("What was the Lumen log flush p95 in the CLI rollout?", "The Lumen CLI log flush p95 was 19 ms in the original rollout."),
    )),
    ("release-follow-up", "2026-05-05", "Lumen CLI release follow-up", (
        ("Record the Lumen CLI log flush p95 after the batching change.", "The current Lumen CLI log flush p95 is 27 ms after batching."),
        ("Did the Lumen CLI rate capture finish?", "Lumen CLI log flush throughput was 230 events/s."),
    )),
    ("operator-check", "2026-05-08", "Lumen desktop operator check", (
        ("How did the latest Lumen desktop log flush behave?", "The current Lumen desktop log flush p95 is 61 ms."),
        ("Do we also have desktop throughput?", "Lumen desktop log flush throughput has not been measured yet."),
    )),
    ("ops-launch", "2026-05-01", "Kepler 디스패처 운영 개시", (
        ("Kepler 디스패처 운영 타임아웃 초기 설정 기록해줘.", "Kepler 디스패처 운영 타임아웃은 초기에 44초였습니다."),
    )),
    ("ops-tuning", "2026-05-07", "Kepler 디스패처 운영 튜닝", (
        ("Kepler 디스패처 운영 타임아웃을 재확인해줘.", "현재 Kepler 디스패처 운영 타임아웃은 31초입니다."),
        ("Kepler 디스패처 운영 p99 지연 측정됐어?", "Kepler 디스패처 운영 p99 지연은 미측정 상태입니다."),
    )),
    ("test-window", "2026-05-10", "Kepler 디스패처 스테이징 테스트", (
        ("Kepler 디스패처 스테이징 타임아웃을 기록해줘.", "Kepler 디스패처 스테이징 타임아웃은 12초입니다."),
        ("Kepler 디스패처 스테이징 p99 지연은?", "Kepler 디스패처 스테이징 p99 지연은 76 ms였습니다."),
    )),
)


@pytest.fixture(scope="module")
def roots(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return _history(tmp_path_factory.mktemp("evidence-scope"), SESSIONS)


def _history(tmp: Path, sessions: tuple) -> dict[str, Path]:
    codex_home = tmp / "codex"
    rollouts = codex_home / "sessions"
    rollouts.mkdir(parents=True)
    paths = {"project_root": tmp / "project", "wiki_root": tmp / "wiki"}
    paths["wiki_root"].mkdir()
    with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at TEXT, cwd TEXT, title TEXT, archived INTEGER)")
        # Intentionally import in reverse order. Recency is the evidence date.
        for name, date, title, turns in reversed(sessions):
            rollout = rollouts / f"{name}.jsonl"
            events = []
            for minute, (request, answer) in enumerate(turns):
                for second, (kind, message) in enumerate((("user_message", request), ("agent_message", answer))):
                    events.append({
                        "timestamp": f"{date}T09:{minute:02d}:{second:02d}Z",
                        "payload": {"type": kind, "message": message},
                    })
            rollout.write_text("\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n", encoding="utf-8")
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0)", (name, str(rollout), date, str(tmp), title))
        db.commit()
    for name, _, _, _ in reversed(sessions):
        run_codex_thread_finalize_pipeline(thread_id=name, codex_home=codex_home, summary_mode="heuristic", **paths)
    return paths


@pytest.mark.parametrize(("mode", "backend"), [("knowledge", "lexical"), ("knowledge", "hybrid"), ("conversation", "auto")])
def test_scope_evaluation(roots, mode, backend):
    if mode == "conversation" and not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required for conversation search")
    if backend == "hybrid":
        if not fts5_trigram_available():
            pytest.skip("SQLite FTS5 trigram required for hybrid search")
        rebuild_search_index(**roots)

    answerable = sum(bool(case.supports) for case in QUERIES)
    hit1 = hit5 = covered = exposed = empty = wrong_missing = 0
    failures = []
    for case in QUERIES:
        hits = search_knowledge(case.text, mode=mode, backend=backend, limit=5, **roots)
        snippets = [f"{hit.title}\n{hit.snippet}" for hit in hits]
        supported = {anchor for anchor in case.supports if any(anchor in snippet for snippet in snippets)}
        conflicts = {anchor for anchor in case.conflicts if any(anchor in snippet for snippet in snippets)}
        best = bool(snippets and any(anchor in snippets[0] for anchor in case.supports))
        if case.supports:
            hit1 += best
            hit5 += bool(supported)
            complete = len(supported) == len(case.supports)
            covered += complete
            exposed += bool(conflicts)
            if not best or not complete or conflicts:
                failures.append((case.text, sorted(supported), sorted(conflicts), snippets))
        else:
            empty += not hits
            wrong_missing += bool(conflicts)
            if conflicts:
                failures.append((case.text, [], sorted(conflicts), snippets))

    missing = len(QUERIES) - answerable
    print(f"{mode}/{backend} hit@1={hit1}/{answerable} any@5={hit5}/{answerable} all@5={covered}/{answerable} "
          f"conflicted@5={exposed}/{answerable} no-hits={empty}/{missing} wrong-missing@5={wrong_missing}/{missing}")
    assert not failures, "\n".join(str(failure) for failure in failures)


@pytest.fixture(scope="module")
def revised_policies(tmp_path_factory):
    paths = _history(tmp_path_factory.mktemp("policy-history"), (
        ("published", "2026-06-02", "Cinder Mill 지침", (
            ("대기 시간 등록", "Cinder Mill 냉각 대기 간격은 42분입니다."),
            ("확인해 줘", "냉각 대기는 42분으로 공지했습니다."),
            ("리포트", "Cinder Mill 검사 보고서의 유효 시간은 72시간입니다."),
            ("로컬 사본", "Cinder Mill 복원용 설정 파일은 9개 버전을 보관합니다."),
            ("실패 보관", "Cinder Mill 실패 로그 보관 한도는 220건입니다."),
            ("업무 시간", "Cinder Mill 현장에는 9시부터 근무자가 있습니다."),
            ("사용자 교육을 운영하는 분께 알릴까요?", "Cinder Mill 4번 건조기 회전 간격을 51분으로 안내했습니다."),
            ("회전은 얼마죠?", "회전 간격은 51분으로 공지합니다."),
            ("언제 도나요?", "4번 건조기의 운영 간격은 51분입니다."),
            ("성공 로그에도?", "220건은 실패 로그에만 적용합니다."),
            ("외부 공유", "분석용 장비 CSV 내려받기 주소는 36시간 뒤 만료되도록 설정했습니다."),
            ("방화문", "화재 대피 명단 보관 한도를 시설마다 350건으로 조정했습니다."),
            ("한도는?", "시설별 명단의 350건은 화재 대피 기록입니다."),
            ("다른 사본", "5번 건조기 회전 간격은 55분입니다."),
        )),
        ("amendment", "2026-06-08", "Cinder Mill 기준 수정", (
            ("조정해 줘", "냉각 대기 간격을 28분으로 갱신했습니다."),
            ("리포트", "검사 보고서의 유효 시간을 48시간으로 정정합니다."),
            ("복원", "복원용 설정 파일은 5개 버전까지 남기도록 변경했습니다."),
            ("다시 점검", "실패 로그 보관 한도를 180건으로 수정했습니다."),
            ("확인", "4번 건조기 회전 간격은 30분으로 수정했습니다."),
            ("파일", "조정한 분석용 장비 CSV 내려받기 주소의 만료 시간은 12시간입니다."),
            ("보관", "화재 대피 명단 보관 한도는 시설당 270건으로 변경했습니다."),
        )),
        ("other-stage", "2026-06-10", "Cinder Mill 다른 장치", (
            ("다른 시간", "가열 대기 간격을 17분으로 정정했습니다."),
            ("다른 자료", "성공 로그 보관 한도를 615건으로 변경했습니다."),
            ("아직 미확정", "냉각 대기 간격을 22분으로 변경할까요?"),
            ("작동 조건", "안전 센서가 꺼지면 작업자가 주황색 깃발을 걸어야 합니다."),
            ("Check the replacement", "The backup pump model number is still undecided."),
            ("Audit the label", "The metering unit part number is FA-392B."),
        )),
        ("other-project", "2026-06-12", "Cinder Hill 시운전", (
            ("정리", "Cinder Hill 냉각 대기 간격을 61분으로 변경했습니다."),
            ("로그", "Cinder Hill 실패 로그 보관 한도를 411건으로 수정했습니다."),
        )),
    ))
    if fts5_trigram_available():
        rebuild_search_index(**paths)
    return paths


@pytest.mark.parametrize(("mode", "backend"), [("knowledge", "lexical"), ("knowledge", "hybrid"), ("conversation", "auto")])
@pytest.mark.parametrize("query", [
    Query("Cinder Mill의 현재 냉각 대기 간격은 몇 분이야?", ("28분",), ("42분", "22분", "61분", "17분")),
    Query("Cinder Mill 냉각 대기로 시간을 얼마나 잡아?", ("28분",), ("42분", "22분", "61분", "17분")),
    Query("6월 8일 조정 이후 Cinder Mill 냉각 대기 간격이 몇 분이지?", ("28분",), ("42분", "22분", "61분")),
    Query("Cinder Mill 초기 냉각 대기 간격은 몇 분이었어?", ("42분",), ("61분", "22분")),
    Query("Cinder Mill 가열 대기 간격은 몇 분?", ("17분",), ("61분", "22분", "42분", "28분")),
    Query("Cinder Mill 검사 보고서의 유효 시간은 몇 시간?", ("48시간",), ("72시간", "9시")),
    Query("What is the current validity period of the Cinder Mill inspection report?", ("48시간",), ("72시간",)),
    Query("Cinder Mill 복원용 설정 파일을 몇 버전이나 보관해?", ("5개 버전",), ("9개 버전",)),
    Query("Cinder Mill 실패 로그는 최근 몇 건까지 보관해?", ("180건",), ("220건", "615건", "411건")),
    Query("Cinder Mill 냉각 간격 변경 전과 현재를 몇 분인지 비교", ("42분", "28분"), ("22분", "61분")),
    Query("Cinder Mill 환경 소음은 몇 dB로 측정됐어?", (), ("분", "시간", "건")),
    Query("Cinder Mill 냉각 대기 간격은 몇 분이야? 안전 센서가 꺼지면 작업자는 어떤 조치를 해야 해?",
          ("28분", "주황색 깃발"), ("42분", "22분", "17분")),
    Query("Cinder Mill 실패 로그 몇 건인지 점검해 줘. 안전 센서가 꺼지면 어떤 조치를 해야 해?",
          ("180건", "주황색 깃발"), ("220건", "615건", "411건")),
    Query("What is the Cinder Mill backup pump model number?", ("undecided",), ("FA-392B", "분")),
    Query("What is the Cinder Mill metering unit part number?", ("FA-392B",), ("undecided", "분")),
    Query("Which serial number did the Cinder Mill compressor receive?", (), ("FA-392B", "undecided")),
    Query("Cinder Mill 4번 건조기는 회전 간격이 몇 분이지?", ("30분",), ("51분", "55분")),
    Query("Cinder Mill 5번 건조기 회전 간격이 몇 분?", ("55분",), ("51분", "30분")),
    Query("Cinder Mill 6번 건조기는 회전 간격이 몇 분이지?", (), ("30분", "51분", "55분")),
    Query("Cinder Mill 6번 건조기 회전 간격은?", (), ("30분", "51분", "55분")),
    Query("Cinder Mill의 현재 3호 건조기 회전 간격은 몇 분이지?", (), ("30분", "51분", "55분")),
    Query("Cinder Mill 4번 건조기와 5번 건조기의 현재 회전 간격은 각각 몇 분?", ("30분", "55분"), ("51분",)),
    Query("What is the current expiry period for Cinder Mill CSV downloads?", ("12시간",), ("36시간", "48시간")),
    Query("Cinder Mill 화재 대피 명단은 현재 몇 건씩 보관할 수 있어?", ("270건",), ("350건", "615건")),
])
def test_amended_policies_remain_bound_to_the_subject_and_quantity(revised_policies, mode, backend, query):
    if backend != "lexical" and not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required")
    hits = search_knowledge(query.text, mode=mode, backend=backend, **revised_policies)
    text = "\n".join(f"{hit.title} {hit.snippet}" for hit in hits)
    assert all(item in text for item in query.supports), text
    assert not any(item in text for item in query.conflicts), text
    if query.supports:
        assert any(item in hits[0].snippet for item in query.supports), text
    else:
        assert not hits, text


@pytest.fixture(scope="module")
def mixed_requests(tmp_path_factory):
    paths = _history(tmp_path_factory.mktemp("mixed-requests"), (
        ("service-old", "2026-10-03", "Elm Point 백업", (
            ("업로드 점검", "Elm Point 5번 장치에는 장치 식별 키 EP-FIVE를 넣었습니다."),
            ("오류 재현", "웹에서 오류를 확인하면 변경 목록을 확인해 주세요."),
        )),
        ("service-work", "2026-10-05", "Elm Point 작업", (
            ("장치용 키", "장치 식별 키는 `ep-unit2-main` 입니다."),
            ("다운로드 위치", "In the web app, download the settings file under Project Options."),
            ("점검 개수", "백업을 세 건 확인했습니다."),
            ("출력이 중단된 경우", "인쇄 대기열이 없으면 경고 문구를 표시합니다. 재연결할 때까지 전송을 막습니다."),
        )),
        ("policy", "2026-10-06", "Elm Point 모바일", (
            ("다른 방법", "모바일 설정 파일은 Mobile Options에서 내려받습니다."),
        )),
    ))
    if fts5_trigram_available():
        rebuild_search_index(**paths)
    return paths


@pytest.mark.parametrize(("mode", "backend"), [("knowledge", "lexical"), ("knowledge", "hybrid"), ("conversation", "auto")])
def test_two_requests_keep_local_constraints_and_one_turn_per_result(mixed_requests, mode, backend):
    if backend != "lexical" and not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required")
    query = "Elm Point 2번 장치에는 어떤 식별 키를 넣었고, 웹 설정 파일은 어디서 내려받아?"
    hits = search_knowledge(query, mode=mode, backend=backend, **mixed_requests)
    text = "\n".join(hit.snippet for hit in hits)
    assert "ep-unit2-main" in text and "Project Options" in text, text
    assert "EP-FIVE" not in text and "Mobile Options" not in text, text
    assert len(set(hit.hit_id for hit in hits)) == len(hits)
    assert search_knowledge(query, mode=mode, backend=backend, limit=1, **mixed_requests) == hits[:1]
    if mode == "conversation":
        one = search_knowledge(query, mode=mode, per_session=1, **mixed_requests)
        assert sum("service-work" in hit.source_path for hit in one) == 1


@pytest.mark.parametrize("mode", ["knowledge", "conversation"])
def test_spelled_count_and_the_condition_in_a_distinct_answer_both_survive(mixed_requests, mode):
    if mode == "conversation" and not fts5_trigram_available():
        pytest.skip("SQLite FTS5 trigram required")
    hits = search_knowledge(
        "Elm Point 백업은 몇 건 확인했어? 인쇄 대기열이 없으면 어떻게 해?", mode=mode, **mixed_requests,
    )
    text = "\n".join(hit.snippet for hit in hits)
    assert "세 건" in text and "경고 문구" in text and "재연결할 때까지" in text, text
