from __future__ import annotations

from pathlib import Path
import json
import os
import sqlite3
from contextlib import closing

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.conversation_index import (
    PASSAGE_CHARS,
    conversation_index_path,
    open_passage,
    query_terms,
    refresh_conversation_index,
    search_conversations,
)
from agent_context_substrate.installed_paths import resolve_project_root, resolve_wiki_root
from agent_context_substrate.query_expansion import search_with_expansions
from agent_context_substrate.retrieval import expand_hit, search_knowledge


@pytest.fixture(autouse=True)
def _no_installed_acs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ACS_CLAUDE_CONFIG", str(tmp_path / "absent.json"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "absent-codex"))
    monkeypatch.delenv("WIKI_PATH", raising=False)


def _write_session(
    root: Path, session: str, messages: list[tuple[str, str]], *,
    title: str = "검사기", timestamp: str | None = "2026-11-16T01:00:00Z",
    started_at: str | None = None,
) -> Path:
    raw = root / "data" / "exports" / "raw" / f"{session}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    body = [
        {"id": n, "role": role, "content": text, "timestamp": timestamp}
        for n, (role, text) in enumerate(messages, start=1)
    ]
    metadata = {"id": session, "title": title, "started_at": started_at}
    raw.write_text(json.dumps({"session": metadata, "messages": body}), encoding="utf-8")
    ledger_path = root / "data" / "index" / "session_ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {"session_finalize": {}}
    ledger["session_finalize"][session] = {
        "session_id": session,
        "status": "completed",
        "updated_at": "2026-11-17T00:00:00Z",
        "artifact_paths": {"raw_export_path": str(raw)},
    }
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    return raw


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "acs"
    _write_session(
        root,
        "s1",
        [
            ("user", "당일 로그가 중간까지만 올라가는 이유가 뭐야?"),
            ("tool", "file_stable_minutes in tool output"),
            ("assistant", "업로더가 멈춘 파일을 다 쓴 것으로 봅니다. 안정 시간 설정을 4시간으로 늘리면 막을 수 있습니다."),
            ("assistant", "다음은 배포 순서입니다. password=hunter2hunter2 문의는 someone@example.com"),
        ],
    )
    _write_session(root, "s2", [("user", "점심 메뉴 추천해줘"), ("assistant", "비빔밥을 권합니다.")], title="점심")
    return root


def test_query_terms_drop_particles_and_question_words() -> None:
    assert query_terms("임시 설정 말고 운영 기준을 알려줘") == ["운영", "기준"]
    assert query_terms("시화 2호기 로그는 Drive 어느 폴더에 있어?") == ["시화", "2호기", "로그", "drive", "폴더"]


def test_finds_an_answer_by_the_question_it_followed(project: Path) -> None:
    hits = search_conversations("당일 로그를 중간까지만 업로드하는 원인", project_root=project)

    assert hits[0].source_type == "conversation"
    assert hits[0].title == "검사기"
    assert any("안정 시간" in hit.snippet for hit in hits)
    assert not any("tool output" in hit.snippet or "비빔밥" in hit.snippet for hit in hits)


def test_interim_guesses_cannot_displace_the_answer(project: Path) -> None:
    path = _write_session(project, "timer", [
        ("user", "Nord retry timer"),
        ("assistant", "Nord retry timer: I will check 90s."),
        ("assistant", "Nord retry timer: I suspect 75s."),
        ("assistant", "Confirmed retry timer is 12s."),
    ])
    raw = json.loads(path.read_text(encoding="utf-8"))
    for message in raw["messages"][1:3]:
        message["phase"] = "commentary"
    raw["messages"][3]["phase"] = "final_answer"
    path.write_text(json.dumps(raw), encoding="utf-8")
    hits = search_conversations("Nord retry timer", project_root=project)
    assert "12s" in hits[0].snippet
    assert all("75s" not in hit.snippet and "90s" not in hit.snippet for hit in hits)
    assert hits[0].provenance[0] == "conversation:timer#passage=3"
    context = open_passage("timer#3", project_root=project)
    assert "commentary" in context and "75s" in context and "12s" in context


def test_latest_correction_survives_session_cap_in_korean_search(tmp_path: Path) -> None:
    _write_session(
        tmp_path,
        "adjustments",
        [("assistant", f"냉각기 보호 설정은 {value}도입니다.") for value in (18, 20, 22, 24)],
    )
    hits = search_conversations("냉각기 보호 설정 최신 값은?", project_root=tmp_path)

    assert [hit.provenance[0] for hit in hits] == [
        "conversation:adjustments#passage=3",
        "conversation:adjustments#passage=2",
    ]
    assert "24도" in hits[0].snippet
    assert "24도" in open_passage("adjustments#3", project_root=tmp_path)


@pytest.mark.parametrize("query", ["냉각기 보호 설정 초기 값은?", "2026-11-16 냉각기 보호 설정"])
def test_historical_queries_keep_lexical_order(tmp_path: Path, query: str) -> None:
    _write_session(
        tmp_path,
        "adjustments",
        [("assistant", f"냉각기 보호 설정은 {value}도입니다.") for value in (18, 24)],
    )
    hits = search_conversations(query, project_root=tmp_path)

    assert "18도" in hits[0].snippet


def test_neutral_query_prefers_newer_same_day_evidence_from_another_session(tmp_path: Path) -> None:
    _write_session(
        tmp_path, "earlier", [("assistant", "The Aurora queue capacity is 8 items.")],
        timestamp="2026-11-16T12:50:00+02:00",
    )
    _write_session(
        tmp_path, "later", [("assistant", "The Aurora queue capacity is 9 items.")],
        timestamp="2026-11-16T11:00:00Z",
    )
    hits = search_conversations("Aurora queue capacity", project_root=tmp_path)

    assert "9 items" in hits[0].snippet
    assert hits[0].snippet.startswith("[2026-11-16 assistant]")


def test_late_import_does_not_make_an_untimed_passage_newer(tmp_path: Path) -> None:
    _write_session(
        tmp_path, "imported", [("assistant", "The Aurora queue capacity is 8 items.")], timestamp=None,
    )
    _write_session(
        tmp_path, "authored", [("assistant", "The Aurora queue capacity is 9 items.")],
    )
    hits = search_conversations("Latest Aurora queue capacity", project_root=tmp_path)

    assert "9 items" in hits[0].snippet
    assert hits[1].snippet.startswith("[2026-11-17 assistant]")


@pytest.mark.parametrize(("date", "expected"), [("18", "8 items"), ("20", "9 items")])
def test_original_session_time_ranks_an_untimed_passage(tmp_path: Path, date: str, expected: str) -> None:
    _write_session(
        tmp_path, "untimed", [("assistant", "The Aurora queue capacity is 8 items.")],
        timestamp=None, started_at="2026-11-19T00:00:00Z",
    )
    _write_session(
        tmp_path, "timed", [("assistant", "The Aurora queue capacity is 9 items.")],
        timestamp=f"2026-11-{date}T00:00:00Z", started_at="2026-11-16T00:00:00Z",
    )
    hits = search_conversations("Latest Aurora queue capacity", project_root=tmp_path)

    assert expected in hits[0].snippet


def test_latest_question_does_not_prefer_newer_weak_evidence(tmp_path: Path) -> None:
    _write_session(tmp_path, "earlier", [("assistant", "Set the Aurora queue capacity limit to 8.")])
    _write_session(
        tmp_path, "later", [("assistant", "The Aurora deployment finished today.")],
        timestamp="2026-11-17T01:00:00Z",
    )
    hits = search_conversations("What is the current Aurora queue capacity limit?", project_root=tmp_path)

    assert "limit to 8" in hits[0].snippet


def test_shortlist_includes_latest_among_many_equal_matches(tmp_path: Path) -> None:
    _write_session(
        tmp_path,
        "adjustments",
        [("assistant", f"Valve pressure threshold is {value} bars.") for value in range(100)],
    )
    hits = search_conversations("Latest valve pressure threshold", project_root=tmp_path)

    assert "99 bars" in hits[0].snippet


def test_incompatible_candidates_do_not_exhaust_the_shortlist(tmp_path):
    _write_session(tmp_path, "other", [
        ("assistant", f"Quartz desktop upload team p95 latency pending. Quartz CLI upload team p95 latency {i} ms.")
        for i in range(90)
    ])
    _write_session(tmp_path, "measured", [
        ("user", "Quartz desktop upload team p95 timing?"), ("assistant", "Measured 26 ms."),
    ])
    hits = search_conversations("What is the Quartz desktop upload team p95 latency in ms?", project_root=tmp_path)
    assert len(hits) == 1 and "26 ms" in hits[0].snippet


def test_unit_filter_runs_before_candidate_limit_and_uses_only_the_answer(tmp_path):
    _write_session(tmp_path, "unrelated", [
        ("assistant", f"Jasper 참가 인원 검증 결과는 {i}건입니다.") for i in range(300)
    ])
    _write_session(tmp_path, "survey", [
        ("user", "Jasper 참가 인원은 42명인가요?"), ("assistant", "확인 결과 Jasper 참가자는 17명입니다."),
    ])
    hits = search_conversations("Jasper 참가 인원 검증 결과는 몇 명?", project_root=tmp_path)
    assert len(hits) == 1 and "17명" in hits[0].snippet
    assert "42명" not in hits[0].snippet + hits[0].title


def test_index_upgrade_retains_the_address_of_the_answer(project):
    ref = "upgrade#2"
    _write_session(project, "upgrade", [
        ("user", "Coral checkout time"), ("assistant", "Take the measurement."),
        ("assistant", "Coral checkout time is 36 ms."),
    ])
    refresh_conversation_index(project)
    before = open_passage(ref, project_root=project)
    with closing(sqlite3.connect(conversation_index_path(project))) as db:
        db.execute("PRAGMA user_version=5")
        db.execute("UPDATE passages SET unit_mask=0")
        db.commit()
    hit = search_conversations("Coral checkout time in ms?", project_root=project)[0]
    assert hit.provenance[0] == "conversation:upgrade#passage=2"
    assert open_passage(ref, project_root=project) == before


def test_ledger_redirect_or_mismatched_session_must_not_substitute_an_export(tmp_path):
    root = tmp_path / "local"
    source = _write_session(root, "local", [("assistant", "Citrine deployment.")])
    foreign = _write_session(tmp_path / "other", "local", [("assistant", "Foreign zircon release.")])
    mismatch = _write_session(root, "misc", [("assistant", "Obsidian launch.")])
    assert search_conversations("Citrine", project_root=root)
    ledger = root / "data/index/session_ledger.json"
    state = json.loads(ledger.read_text(encoding="utf-8"))
    del state["session_finalize"]["misc"]
    for target in (foreign, mismatch):
        state["session_finalize"]["local"]["artifact_paths"]["raw_export_path"] = str(target)
        ledger.write_text(json.dumps(state), encoding="utf-8")
        assert not search_conversations("Citrine zircon Obsidian", project_root=root)
    # The Hermes adapter uses exports/<session>.json, outside the raw/ subdirectory.
    hermes = source.parents[1] / "local.json"
    hermes.write_bytes(source.read_bytes())
    state["session_finalize"]["local"]["artifact_paths"]["raw_export_path"] = str(hermes)
    ledger.write_text(json.dumps(state), encoding="utf-8")
    assert "Citrine" in search_conversations("Citrine", project_root=root)[0].snippet


def test_preview_keeps_explicit_measurement_and_its_caveat(tmp_path):
    _write_session(tmp_path, "report", [
        ("assistant", "연산 시간 단축과 배치 처리 성능을 비교합니다.\n" + "가" * 620
         + "\n배치 처리 시간 35% 단축은 예상치이며 실측하지 않았습니다."),
    ])
    hits = search_conversations("연산 시간 단축 배치 처리 성능이 35% 좋아졌어?", project_root=tmp_path)
    assert "35% 단축은 예상치이며 실측하지 않았습니다" in hits[0].snippet


def test_open_shows_neighbours_and_masks_secrets(project: Path) -> None:
    hit = search_conversations("안정 시간 설정", project_root=project)[0]

    text = open_passage(hit.provenance[0].removeprefix("conversation:").replace("#passage=", "#"), project_root=project)

    assert "중간까지만 올라가는" in text and "배포 순서" in text and "<- match" in text
    assert "hunter2" not in text and "someone@example.com" not in text
    with pytest.raises(ValueError, match="search again"):
        open_passage("s1#99", project_root=project)
    with pytest.raises(ValueError, match="SESSION#NUMBER"):
        open_passage("s1", project_root=project)


def test_matched_request_not_earliest_neighbour_labels_the_answer(tmp_path: Path) -> None:
    _write_session(tmp_path, "surfaces", [
        ("user", "desktop timing"), ("assistant", "Desktop took 60 ms."),
        ("user", "CLI timing"), ("assistant", "CLI took 24 ms."),
    ])
    refresh_conversation_index(tmp_path)
    passage = open_passage("surfaces#3", project_root=tmp_path)
    assert passage.splitlines()[1] == "Request: CLI timing"
    assert "other request)]\nDesktop took 60 ms." in passage
    assert "<- match]\nCLI took 24 ms." in passage


def test_unix_milliseconds_and_iso_use_the_same_clock_and_history_is_available(tmp_path, capsys):
    _write_session(tmp_path, "alpha", [("assistant", "Cedar CLI p95 latency 20 ms.")],
                   timestamp="2026-01-01T01:00:00Z")
    _write_session(tmp_path, "zulu", [("assistant", "Cedar CLI p95 latency 15 ms.")],
                   timestamp="1767225600000")  # 2026-01-01T00:00:00Z
    query = "Current Cedar CLI p95 latency in ms?"
    latest = search_conversations(query, project_root=tmp_path)
    assert len(latest) == 1 and "20 ms" in latest[0].snippet
    earliest = search_conversations("Original Cedar CLI p95 latency in ms?", project_root=tmp_path)
    assert "15 ms" in earliest[0].snippet and "2026-01-01" in earliest[0].snippet
    assert main(["recall", "--project-root", str(tmp_path), "--include-history", "--json", query]) == 0
    hits = json.loads(capsys.readouterr().out)["conversations"]
    assert {hit["source_path"] for hit in hits} == {"conversations.sqlite:alpha:0", "conversations.sqlite:zulu:0"}


def test_value_queries_ignore_path_components_and_inferred_import_dates(tmp_path):
    _write_session(tmp_path, "logs", [
        ("user", "Juniper connection test"),
        ("assistant", "Juniper connection logs: /tmp/TEST_LOGS/output.log. No error code recorded."),
        ("assistant", "Juniper release date is pending."),
    ])
    query = "What error code was displayed for the Juniper connection?"
    assert not search_conversations(query, project_root=tmp_path)
    assert not search_conversations("What is the Juniper release date?", project_root=tmp_path)
    _write_session(tmp_path, "events", [
        ("assistant", "Juniper connection failed with error code IO_409."),
        ("assistant", "Juniper release date is 2026-11-29."),
    ])
    assert "IO_409" in search_conversations(query, project_root=tmp_path)[0].snippet
    assert "2026-11-29" in search_conversations("What is the Juniper release date?", project_root=tmp_path)[0].snippet


def test_coherent_answer_beats_scattered_query_terms_with_a_long_shared_word(tmp_path):
    _write_session(tmp_path, "pilot", [
        ("user", "업무 기록"),
        ("assistant", "시범사업 로그 수집. 본문 검색. 실제 예산. 정책 변경. 통과 기준. 측정 대기."),
        ("assistant", "시범사업 로그를 검토했다. 예산 변경 공지. 업무 검색."),
        ("user", "검사 요청"),
        ("assistant", "실제 로그 검색 측정 기준을 통과했습니다."),
    ])
    hits = search_conversations("시범사업 실제 로그 검색 측정 통과 기준?", project_root=tmp_path)
    assert "통과했습니다" in hits[0].snippet


def test_repeated_chunks_do_not_hide_a_second_relevant_request(tmp_path):
    subject = "Arbor handler integration smoke test evidence"
    long_answer = "\n".join(f"{subject} {n}. " + "x" * (PASSAGE_CHARS - 60) for n in range(3))
    _write_session(tmp_path, "history", [
        ("user", "Arbor review"), ("assistant", f"{subject} confirmed."),
        ("user", "Arbor summary"), ("assistant", long_answer),
    ])
    hits = search_conversations(subject + "?", project_root=tmp_path)
    assert len(hits) == 2 and "confirmed" in hits[1].snippet
    assert "summary" in open_passage("history#5", project_root=tmp_path)


def test_per_session_limit_can_be_widened_without_disabling_scope_checks(tmp_path, capsys):
    _write_session(tmp_path, "deep", [
        ("assistant", f"Arbor CLI inspection step {n}") for n in range(6)
    ] + [("assistant", "Arbor desktop inspection step 99")])
    query = "Arbor CLI inspection"
    assert len(search_conversations(query, project_root=tmp_path)) == 2
    options = ["--project-root", str(tmp_path), "--wiki-root", str(tmp_path / "wiki"), "--json",
               "--limit", "4", "--per-session", "5"]
    assert main(["recall", query, *options]) == 0
    results = json.loads(capsys.readouterr().out)["conversations"]
    assert len(results) == 4 and all("desktop" not in item["snippet"] for item in results)
    assert main(["search-knowledge", "--mode", "conversation", "--query", query, *options]) == 0
    assert json.loads(capsys.readouterr().out) == results
    assert main(["recall", query, "--per-session", "0"]) == 2
    with pytest.raises(ValueError, match="conversation mode"):
        search_knowledge(query, project_root=tmp_path, wiki_root=tmp_path, per_session=3)


def test_expanded_conversation_queries_share_the_session_cap(tmp_path):
    _write_session(tmp_path, "one", [("assistant", "Assembly notes"), ("assistant", "Packing notes")])
    _write_session(tmp_path, "two", [("assistant", "Shipping notes")])
    hits = search_with_expansions(
        "Assembly", expansions=["Packing", "Shipping"], mode="conversation", per_session=1,
        project_root=tmp_path, wiki_root=tmp_path / "wiki",
    )
    assert [hit.source_path for hit in hits] == ["conversations.sqlite:one:0", "conversations.sqlite:two:0"]


def test_index_follows_changed_archived_and_removed_exports(project: Path) -> None:
    import gzip

    assert refresh_conversation_index(project).updated == 2
    assert refresh_conversation_index(project).updated == 0

    raw = _write_session(project, "s2", [("user", "저녁은?"), ("assistant", "칼국수입니다.")])
    os.utime(raw, ns=(1, 1))
    assert refresh_conversation_index(project).updated == 1
    assert not search_conversations("비빔밥", project_root=project)
    assert search_conversations("칼국수", project_root=project)

    archive = raw.with_name(raw.name + ".gz")
    archive.write_bytes(gzip.compress(raw.read_bytes()))
    os.utime(archive, ns=(1, 1))
    raw.unlink()
    assert refresh_conversation_index(project).updated == 0
    archive.unlink()
    refresh_conversation_index(project)
    assert not search_conversations("칼국수", project_root=project)


def test_rebuild_and_incremental_refresh_return_the_same_evidence(project: Path) -> None:
    refresh_conversation_index(project)
    # A change, a new session with repeated answers and an unchanged
    # session should have identical search terms, ranking and saved links.
    _write_session(project, "s1", [("user", "압력계"), ("assistant", "Cobalt gauge 교체 후 정상입니다.")])
    _write_session(project, "s3", [("user", "담당"), ("assistant", "Cobalt 담당자는 수진입니다.")] * 3)
    assert refresh_conversation_index(project).updated == 2

    def results():
        return [
            [(hit.hit_id, hit.snippet, hit.score) for hit in search_conversations(q, project_root=project)]
            for q in ("Cobalt", "진입니다", "비빔밥", "업로더")
        ]

    incremental = results()
    assert [len(hits) for hits in incremental] == [2, 1, 1, 0]
    conversation_index_path(project).unlink()
    assert refresh_conversation_index(project).updated == 3
    assert results() == incremental


@pytest.mark.parametrize("change", ["deleted", "edited", "unlisted"])
def test_locked_index_requires_a_current_export_before_search(tmp_path, monkeypatch, change):
    from agent_context_substrate import conversation_index as index

    raw = _write_session(tmp_path, "press", [("assistant", "Keep the cobalt worksheet.")])
    refresh_conversation_index(tmp_path)
    monkeypatch.setattr(index, "_LOCK_TIMEOUT_SECONDS", 0.01)
    with closing(sqlite3.connect(conversation_index_path(tmp_path))) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert search_conversations("cobalt", project_root=tmp_path)
        if change == "deleted":
            raw.unlink()
        elif change == "edited":
            _write_session(tmp_path, "press", [("assistant", "Use the amber worksheet.")])
            os.utime(raw, ns=(1, 1))
        else:
            (tmp_path / "data/index/session_ledger.json").write_text("{}", encoding="utf-8")
        for history in (False, True):
            assert not search_conversations("cobalt", project_root=tmp_path, include_history=history)
    assert not search_conversations("cobalt", project_root=tmp_path)
    if change == "edited":
        assert search_conversations("amber", project_root=tmp_path)


def test_damaged_index_is_rebuilt(project: Path) -> None:
    conversation_index_path(project).write_bytes(b"not a database" * 100)

    assert search_conversations("비빔밥", project_root=project)


def test_preserved_timestamp_does_not_keep_stale_text(tmp_path):
    raw = _write_session(tmp_path, "orders", [("assistant", "Keep the cobalt worksheet.")])
    before = raw.stat()
    hit = search_conversations("cobalt", project_root=tmp_path)[0]
    _write_session(tmp_path, "orders", [("assistant", "Use the new amber reference.")])
    os.utime(raw, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert not search_conversations("cobalt", project_root=tmp_path)
    assert search_conversations("amber", project_root=tmp_path)
    with pytest.raises(ValueError, match="search again"):
        expand_hit(hit.hit_id, project_root=tmp_path, wiki_root=tmp_path / "wiki")


@pytest.mark.parametrize("changed", ["ledger", "source"])
def test_concurrent_removal_during_ranking_cannot_return_an_old_preview(tmp_path, monkeypatch, changed):
    from agent_context_substrate import conversation_index as index

    raw = _write_session(tmp_path, "card", [("assistant", "Keep the cobalt worksheet.")])
    rank = index._ranked_rows

    def remove_after_ranking(*args, **kwargs):
        rows = rank(*args, **kwargs)
        assert rows
        if changed == "source":
            raw.unlink()
        else:
            (tmp_path / "data/index/session_ledger.json").write_text("{}", encoding="utf-8")
        return rows

    monkeypatch.setattr(index, "_ranked_rows", remove_after_ranking)
    assert not search_conversations("cobalt", project_root=tmp_path)


def test_non_corruption_error_does_not_delete_the_index(tmp_path, monkeypatch):
    from agent_context_substrate import conversation_index as index

    _write_session(tmp_path, "card", [("assistant", "Keep the cobalt worksheet.")])
    refresh_conversation_index(tmp_path)
    path = conversation_index_path(tmp_path)
    original = path.read_bytes()

    def unavailable(*args):
        raise sqlite3.DatabaseError("unsupported feature")

    monkeypatch.setattr(index, "_snapshot", unavailable)
    with pytest.raises(sqlite3.DatabaseError, match="unsupported feature"):
        search_conversations("cobalt", project_root=tmp_path)
    assert path.read_bytes() == original


def test_forks_count_once_and_long_messages_are_split(project: Path) -> None:
    long_text = "\n".join(f"{n}번째 줄 무향실 기록" for n in range(400))
    for session in ("f1", "f2"):
        _write_session(project, session, [("user", "무향실?"), ("assistant", long_text), ("assistant", "x" * 5000)])

    hits = search_conversations("무향실 기록", project_root=project, limit=10)

    assert len(hits) == len({hit.snippet for hit in hits})
    assert all(len(hit.snippet) < PASSAGE_CHARS for hit in hits)


def test_repeated_messages_keep_source_ids_without_renumbering_old_links(tmp_path: Path) -> None:
    messages = [
        ("user", "First motor"), ("assistant", "Ready for service."),
        ("user", "Second motor"), ("assistant", "Ready for service."),
        ("user", "First motor"), ("assistant", "Check the gasket."),
    ]
    _write_session(tmp_path, "factory", messages)
    refresh_conversation_index(tmp_path)
    with closing(sqlite3.connect(conversation_index_path(tmp_path))) as db:
        rows = db.execute("SELECT message_id, request_id, position FROM passages ORDER BY sequence").fetchall()
    assert [(mid, rid) for mid, rid, _ in rows] == [(1, 1), (2, 1), (3, 3), (4, 3), (5, 5), (6, 5)]
    assert [rows[i][2] for i in (0, 1, 2, 5)] == [0, 1, 2, 3]
    assert "Check the gasket." in open_passage("factory#3", project_root=tmp_path)
    repeat = f"factory#{rows[3][2]}"
    detail = open_passage(repeat, project_root=tmp_path)
    assert "Request: Second motor" in detail and "assistant <- match]\nReady for service." in detail
    assert "other request)]\nCheck the gasket." in detail
    _write_session(tmp_path, "factory", [*messages, ("user", "Run final assembly")])
    assert refresh_conversation_index(tmp_path).updated == 1
    assert open_passage(repeat, project_root=tmp_path) == detail
    assert "Run final assembly" in open_passage("factory#4", project_root=tmp_path)


def test_identical_commentary_cannot_hide_a_later_final_answer(tmp_path: Path) -> None:
    raw = _write_session(tmp_path, "service", [
        ("user", "Motor"), ("assistant", "The gasket requires replacement."),
        ("assistant", "The gasket requires replacement."),
    ])
    data = json.loads(raw.read_text(encoding="utf-8"))
    data["messages"][1]["phase"] = "commentary"
    raw.write_text(json.dumps(data), encoding="utf-8")
    hits = search_conversations("gasket replacement", project_root=tmp_path)
    assert len(hits) == 1
    detail = expand_hit(hits[0].hit_id, project_root=tmp_path, wiki_root=tmp_path / "wiki")
    assert "assistant <- match]" in detail.content and "commentary <- match]" not in detail.content


def test_search_knowledge_mode_and_expand(project: Path, tmp_path: Path) -> None:
    hit = search_knowledge("비빔밥", project_root=project, wiki_root=tmp_path, mode="conversation")[0]

    detail = expand_hit(hit.hit_id, project_root=project, wiki_root=tmp_path)

    assert "점심 메뉴 추천해줘" in detail.content


def test_saved_hit_rejects_position_reuse_and_missing_raw_even_after_refresh(tmp_path):
    root = tmp_path / "project"
    options = dict(project_root=root, wiki_root=tmp_path / "wiki")
    prompt = ("user", "Record measured latency")
    raw = _write_session(root, "claims", [prompt, ("assistant", "Probe latency was 32 ms.")])
    hit = search_conversations("Probe latency in ms", project_root=root)[0]
    opened = expand_hit(hit.hit_id, **options)
    assert "32 ms" in opened.content
    ref = opened.metadata["reference"]
    # A new question/answer can occupy exactly the same index position.
    _write_session(root, "claims", [prompt, ("assistant", "Probe latency was 68 ms.")])
    os.utime(raw, ns=(1, 1))
    with pytest.raises(ValueError, match="search again"):
        open_passage(ref, project_root=root)
    fresh = search_conversations("Probe latency in ms", project_root=root)[0]
    assert "68 ms" in expand_hit(fresh.hit_id, **options).content
    for history in (True, False):
        with pytest.raises(ValueError, match="search again"):
            expand_hit(hit.hit_id, **options, include_history=history)
    raw.unlink()
    with pytest.raises(ValueError, match="search again"):
        expand_hit(fresh.hit_id, **options)


def test_saved_hit_survives_append_and_opens_only_current_neighbours(tmp_path):
    root = tmp_path / "project"
    options = dict(project_root=root, wiki_root=tmp_path / "wiki")
    messages = [("user", "Review the proxy"), ("assistant", "Set the tunnel to read only.")]
    _write_session(root, "network", messages)
    hit = search_conversations("tunnel", project_root=root)[0]
    _write_session(root, "network", [*messages, ("user", "Check the service as well.")])
    before = expand_hit(hit.hit_id, **options)
    refresh_conversation_index(root)
    after = expand_hit(hit.hit_id, **options)
    assert "Check the service" in before.content and before.content == after.content


def test_recall_runs_from_any_folder(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "업로더.md").write_text("# 업로더\n\n안정 시간 설정 설명\n", encoding="utf-8")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"project_root": str(project), "wiki_root": str(wiki)}), encoding="utf-8")
    monkeypatch.setenv("ACS_CLAUDE_CONFIG", str(config))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert main(["recall", "안정 시간", "설정"]) == 0
    output = capsys.readouterr().out
    assert "ref: s1#" in output and "## Wiki: 업로더" in output
    reference = output.split("ref: ")[1].splitlines()[0]
    assert main(["recall", "--open", reference]) == 0
    assert "중간까지만" in capsys.readouterr().out
    assert main(["recall"]) == 2


def test_path_resolution_prefers_explicit_then_local_data(project: Path, tmp_path: Path) -> None:
    assert resolve_project_root(str(tmp_path / "given"), cwd=project) == tmp_path / "given"
    assert resolve_project_root(None, cwd=project) == project
    assert resolve_project_root(None, cwd=tmp_path) == tmp_path
    assert resolve_wiki_root(None, project_root=project, default=tmp_path / "w") == tmp_path / "w"


@pytest.mark.parametrize("copies", [80, 500])
def test_repeated_answer_does_not_crowd_out_other_sessions(tmp_path: Path, copies: int) -> None:
    brief = [("user", "Help."), ("assistant", "File recovery.")]
    _write_session(tmp_path, "repeated", brief * copies, title="Notes")
    _write_session(
        tmp_path, "detailed", [("assistant", "File recovery can reopen the last clean snapshot saved during setup.")],
        title="Notes",
    )

    hits = search_conversations("file recovery", project_root=tmp_path)
    assert len(hits) == 2
    assert any("clean snapshot" in hit.snippet for hit in hits)
    with closing(sqlite3.connect(conversation_index_path(tmp_path))) as db:
        position = db.execute(
            "SELECT position FROM passages WHERE session = ? AND message_id = ?", ("repeated", 2 * copies),
        ).fetchone()[0]
    repeated_hit = next(hit for hit in hits if "detailed" not in hit.source_path)
    assert repeated_hit.provenance == [f"conversation:repeated#passage={position}"]
    opened = expand_hit(repeated_hit.hit_id, project_root=tmp_path, wiki_root=tmp_path / "wiki")
    assert "Request: Help." in opened.content and "assistant <- match]" in opened.content


def test_repeated_rendering_preserves_chronology_and_request_scope(tmp_path: Path) -> None:
    original = [("user", "Gasket replacement on assembly belt"), ("assistant", "The gasket requires replacement.")]
    separate = [("user", "Gasket replacement on cooling pump"), original[1]]
    raw_path = _write_session(tmp_path, "service", original + separate + original, title="Maintenance notes")
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    for pair, date in zip((raw["messages"][i:i+2] for i in range(0, 6, 2)), ("01", "05", "09"), strict=True):
        for message in pair:
            message["timestamp"] = f"2026-01-{date}T09:00:00Z"
    raw_path.write_text(json.dumps(raw), encoding="utf-8")

    latest = search_conversations("Gasket replacement", project_root=tmp_path)
    assert len(latest) == 2
    assert any("2026-01-09" in hit.snippet for hit in latest)
    assert any("2026-01-05" in hit.snippet for hit in latest)
    assert not any("2026-01-01" in hit.snippet for hit in latest)
    earliest = search_conversations("Original gasket replacement", project_root=tmp_path)
    assert any("2026-01-01" in hit.snippet for hit in earliest)
    assert any("2026-01-05" in hit.snippet for hit in earliest)


def test_search_uses_visible_occurrence_when_repeat_was_withdrawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_context_substrate import conversation_index
    from agent_context_substrate.withdrawals import WithdrawnSession

    turn = [("user", "Help."), ("assistant", "File recovery can reopen the last snapshot.")]
    _write_session(tmp_path, "repeated", turn * 2)
    newest = search_conversations("file recovery", project_root=tmp_path)[0]
    assert newest.provenance != ["conversation:repeated#passage=1"]

    retired = {"repeated": WithdrawnSession(message_ids=frozenset({4}), texts=(), rows=[])}
    monkeypatch.setattr(conversation_index, "withdrawn_sources", lambda *_args, **_kwargs: retired)
    hits = search_conversations("file recovery", project_root=tmp_path)
    assert len(hits) == 1
    assert hits[0].provenance == ["conversation:repeated#passage=1"]
    detail = expand_hit(hits[0].hit_id, project_root=tmp_path, wiki_root=tmp_path / "wiki")
    assert detail.content.count("File recovery can reopen the last snapshot.") == 1
    historical = search_conversations("file recovery", project_root=tmp_path, include_history=True)
    assert any(hit.provenance == ["conversation:repeated#passage=1"] for hit in historical)
