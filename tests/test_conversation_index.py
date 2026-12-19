from __future__ import annotations

from pathlib import Path
import json
import os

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
from agent_context_substrate.retrieval import expand_hit, search_knowledge


@pytest.fixture(autouse=True)
def _no_installed_acs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ACS_CLAUDE_CONFIG", str(tmp_path / "absent.json"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "absent-codex"))
    monkeypatch.delenv("WIKI_PATH", raising=False)


def _write_session(root: Path, session: str, messages: list[tuple[str, str]], *, title: str = "검사기") -> Path:
    raw = root / "data" / "exports" / "raw" / f"{session}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    body = [
        {"id": n, "role": role, "content": text, "timestamp": "2026-11-16T01:00:00Z"}
        for n, (role, text) in enumerate(messages, start=1)
    ]
    raw.write_text(json.dumps({"session": {"id": session, "title": title}, "messages": body}), encoding="utf-8")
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
    assert query_terms("시화 2호기 로그는 Drive 어느 폴더에 있어?") == ["시화", "2호기", "로그", "drive", "폴더"]


def test_finds_an_answer_by_the_question_it_followed(project: Path) -> None:
    hits = search_conversations("당일 로그를 중간까지만 업로드하는 원인", project_root=project)

    assert hits[0].source_type == "conversation"
    assert hits[0].title == "검사기"
    assert any("안정 시간" in hit.snippet for hit in hits)
    assert not any("tool output" in hit.snippet or "비빔밥" in hit.snippet for hit in hits)


def test_open_shows_neighbours_and_masks_secrets(project: Path) -> None:
    hit = search_conversations("안정 시간 설정", project_root=project)[0]

    text = open_passage(hit.provenance[0].removeprefix("conversation:").replace("#passage=", "#"), project_root=project)

    assert "중간까지만 올라가는" in text and "배포 순서" in text and "<- match" in text
    assert "hunter2" not in text and "someone@example.com" not in text
    with pytest.raises(ValueError, match="search again"):
        open_passage("s1#99", project_root=project)
    with pytest.raises(ValueError, match="SESSION#NUMBER"):
        open_passage("s1", project_root=project)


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


def test_damaged_index_is_rebuilt(project: Path) -> None:
    conversation_index_path(project).write_bytes(b"not a database" * 100)

    assert search_conversations("비빔밥", project_root=project)


def test_forks_count_once_and_long_messages_are_split(project: Path) -> None:
    long_text = "\n".join(f"{n}번째 줄 무향실 기록" for n in range(400))
    for session in ("f1", "f2"):
        _write_session(project, session, [("user", "무향실?"), ("assistant", long_text), ("assistant", "x" * 5000)])

    hits = search_conversations("무향실 기록", project_root=project, limit=10)

    assert len(hits) == len({hit.snippet for hit in hits})
    assert all(len(hit.snippet) < PASSAGE_CHARS for hit in hits)


def test_search_knowledge_mode_and_expand(project: Path, tmp_path: Path) -> None:
    hit = search_knowledge("비빔밥", project_root=project, wiki_root=tmp_path, mode="conversation")[0]

    detail = expand_hit(hit.hit_id, project_root=project, wiki_root=tmp_path)

    assert "점심 메뉴 추천해줘" in detail.content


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
