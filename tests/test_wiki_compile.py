from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from agent_context_substrate.cli import build_parser
from agent_context_substrate.codex_exec import MAX_ARGUMENT_PROMPT_CHARS, CodexExecRuntime
from agent_context_substrate.commands.wiki_compile import handle_wiki_compile_command
from agent_context_substrate.llm_runtime import LLMInputSafetyOptions
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.wiki_compile import Draft, build_draft, load_draft
from agent_context_substrate.wiki_evidence import Note, TopicEvidence, load_evidence, plan_reading, read_talk
from agent_context_substrate.wiki_patches import WikiPatchOperation, WikiPatchProposal, apply_wiki_patch_proposal
from agent_context_substrate.wiki_publish import PublishRefused, compile_dir_for, compiled_page_covering, plan_publish, publish
from agent_context_substrate.wiki_topics import WikiTopic, load_topics, save_topic


TOPIC = WikiTopic(page="마이크 앱", scope="마이크 검사 앱", terms=("마이크",), replaces=("Old Mic",), min_mentions=2)


def _session(project: Path, session: str, contents: list[tuple[str, str]], cwd: str = "C:/work") -> Path:
    raw = project / "data" / "exports" / "raw" / f"{session}.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    messages = [{"role": role, "content": text, "timestamp": "2026-11-0%dT00:00:00Z" % n} for n, (role, text) in enumerate(contents, 1)]
    raw.write_text(json.dumps({"session": {"cwd": cwd}, "messages": messages}, ensure_ascii=False), encoding="utf-8")
    ledger = project / "data" / "index" / "session_ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else {"session_finalize": {}}
    data["session_finalize"][session] = {
        "session_id": session,
        "status": "completed",
        "updated_at": "2026-11-05T00:00:00Z",
        "artifact_paths": {"raw_export_path": str(raw)},
    }
    ledger.write_text(json.dumps(data), encoding="utf-8")
    return raw


@pytest.fixture
def paths(tmp_path: Path) -> HarnessPaths:
    project, wiki = tmp_path / "project", tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "index.md").write_text(
        "# Wiki Index\n\n## Pages\n- [[Old Mic]] — 예전 설명\n- [[Other]] — 다른 문서\n", encoding="utf-8"
    )
    (wiki / "Old Mic.md").write_text("---\ntitle: Old Mic\n---\n# Old Mic\n옛 내용\n", encoding="utf-8")
    (wiki / "Other.md").write_text("# Other\n[[Old Mic#절|앱]] 과 [[Old Mic]]\n", encoding="utf-8")
    _session(
        project,
        "s1",
        [
            ("user", "마이크 앱에서 마이크 한계값을 바꿔 주세요"),
            ("assistant", "마이크 앱의 한계값을 45로 바꿨습니다."),
            ("user", "고맙습니다"),
            ("assistant", "전혀 다른 이야기입니다"),
        ],
    )
    return HarnessPaths(project_root=project, wiki_root=wiki)


class FakeLLM:
    """Reads the prompts like a model would: notes from the talk, a page from the notes, verdicts per claim."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.prompts: list[str] = []
        self.verdicts: dict[str, dict[str, object]] = {}
        self.quote = "한계값을 45로 바꿨습니다"
        self.fail_reading = False

    def __call__(self, prompt: str, schema: dict[str, object], label: str) -> dict[str, object]:
        self.calls.append(label)
        self.prompts.append(prompt)
        if label == "wiki evidence":
            if self.fail_reading:
                raise RuntimeError("usage limit")
            item = {"topic": "t1", "fact": "한계값은 45다.", "quote": self.quote, "message": 2, "state": "durable"}
            return {"notes": [item, {**item, "quote": "원문에 없는 인용문입니다"}]}
        if label == "wiki page":
            claim = {"text": "한계값은 45다.", "notes": [1]}
            return {
                "definition": {"text": "마이크 검사 앱이다.", "notes": [1]},
                "summary": [claim, {"text": "출처 없는 문장", "notes": [99]}],
                "sections": [
                    {
                        "heading": "한계값",
                        "blocks": [
                            {"kind": "paragraph", "sentences": [{"text": "본문 문장이다.", "notes": [1]}], "header": [], "rows": []},
                            {
                                "kind": "table",
                                "sentences": [],
                                "header": ["항목", "값"],
                                "rows": [{"cells": ["a|b", "45"], "notes": [1]}, {"cells": ["칸 부족"], "notes": [1]}],
                            },
                        ],
                    }
                ],
                "terms": [{"term": "THD", "meaning": "전고조파왜곡률", "notes": []}],
            }
        results = []
        for number, claim in re.findall(r"### (\d+)\n(?:COLUMNS: .*\n)?CLAIM: (.*)", prompt):
            result = {"id": int(number), "verdict": "supported", "reason": "", "text": "", "cells": []}
            results.append({**result, **self.verdicts.get(claim, {})})
        return {"results": results}


def _run(paths: HarnessPaths, *extra: str, llm: FakeLLM | None = None) -> int:
    args = build_parser().parse_args(
        ["wiki-compile", "--project-root", str(paths.project_root), "--wiki-root", str(paths.wiki_root), *extra]
    )
    return handle_wiki_compile_command(args=args, llm=llm)


def test_build_then_publish_replaces_the_old_page(paths, capsys):
    save_topic(paths.wiki_root, TOPIC)
    llm = FakeLLM()
    assert _run(paths, "--build", llm=llm) == 0
    evidence = load_evidence(compile_dir_for(paths.project_root), TOPIC.page)
    assert [note.quote for note in evidence.notes] == [llm.quote]  # the invented quote is gone
    assert "전혀 다른 이야기" not in llm.prompts[0]
    assert (paths.wiki_root / "Old Mic.md").exists()  # a build does not touch the wiki

    assert _run(paths, "--publish") == 0
    assert not (paths.wiki_root / "마이크 앱.md").exists()
    assert _run(paths, "--publish", "--yes") == 0
    page = (paths.wiki_root / "마이크 앱.md").read_text(encoding="utf-8")
    assert "> 마이크 검사 앱이다.[^1]" in page
    assert "출처 없는 문장" not in page and "칸 부족" not in page
    assert "| a\\|b | 45[^1] |" in page
    assert "| THD | 전고조파왜곡률 (일반 용어 설명) |" in page
    assert "[^1]: 2026-11-02 · `packet:s1`" in page
    assert "status: compiled" in page and 'aliases: ["Old Mic"]' in page
    assert not (paths.wiki_root / "Old Mic.md").exists()
    assert (paths.wiki_root / "Other.md").read_text(encoding="utf-8") == "# Other\n[[마이크 앱|앱]] 과 [[마이크 앱]]\n"
    index = (paths.wiki_root / "index.md").read_text(encoding="utf-8")
    assert "- [[마이크 앱]] — 마이크 검사 앱이다.\n- [[Other]] — 다른 문서" in index and "Old Mic" not in index
    backups = list((paths.data_dir / "wiki_patches" / "compile-backups").rglob("Old Mic.md"))
    assert len(backups) == 1 and "옛 내용" in backups[0].read_text(encoding="utf-8")
    assert "wiki-compile | 마이크 앱" in (paths.wiki_root / "log.md").read_text(encoding="utf-8")


def test_second_build_reads_only_new_messages(paths, capsys):
    save_topic(paths.wiki_root, TOPIC)
    _run(paths, "--build", llm=FakeLLM())
    again = FakeLLM()
    assert _run(paths, "--build", llm=again) == 0
    assert again.calls == []
    _session(paths.project_root, "s2", [("user", "마이크 마이크 새 질문입니다"), ("assistant", "마이크 한계값을 45로 바꿨습니다 또.")])
    third = FakeLLM()
    _run(paths, "--build", llm=third)
    assert third.calls.count("wiki evidence") == 1
    assert "고맙습니다" not in third.prompts[0]
    assert "CURRENT VERSION" in next(p for p in third.prompts if p.startswith("Write one"))


def test_interrupted_reading_is_continued_later(paths, capsys):
    save_topic(paths.wiki_root, TOPIC)
    broken = FakeLLM()
    broken.fail_reading = True
    assert _run(paths, "--build", llm=broken) == 1
    assert load_evidence(compile_dir_for(paths.project_root), TOPIC.page).read == []
    assert "usage limit" in capsys.readouterr().out
    assert _run(paths, "--build", llm=FakeLLM()) == 0


def test_status_needs_no_llm(paths, capsys):
    save_topic(paths.wiki_root, TOPIC)
    assert _run(paths) == 0
    assert "notes=0 unread_messages=3 draft=none" in capsys.readouterr().out


def test_corrected_claims_are_checked_again_and_unproven_ones_dropped(paths):
    llm = FakeLLM()
    llm.verdicts = {
        "한계값은 45다.": {"verdict": "partly", "text": "한계값을 45로 바꿨다."},
        "본문 문장이다.": {"verdict": "unsupported", "reason": "없음"},
        "a|b | 45": {"verdict": "partly", "cells": ["다른", "46"]},
        "다른 | 46": {"verdict": "partly", "cells": ["또", "47"]},
    }
    note = Note(1, "사실", "인용", "문맥", "2026-11-02", "assistant", "s1", "durable")
    evidence = TopicEvidence(TOPIC.page, [note])
    with pytest.raises(RuntimeError, match="no section"):
        build_draft(TOPIC, evidence, other_pages=[], llm=llm, language="ko")
    del llm.verdicts["본문 문장이다."]
    draft = build_draft(TOPIC, evidence, other_pages=[], llm=llm, language="ko")
    assert "한계값을 45로 바꿨다.[^1]" in draft.body
    assert "46" not in draft.body and "47" not in draft.body
    assert draft.counts == {"claims": 5, "corrected": 1, "removed": 1, "notes": 1}


def test_claim_without_a_verdict_is_not_published(paths):
    llm = FakeLLM()
    llm.verdicts = {"한계값은 45다.": {"id": 999}}
    evidence = TopicEvidence(TOPIC.page, [Note(1, "f", "q", "c", "", "user", "s1", "durable")])
    draft = build_draft(TOPIC, evidence, other_pages=[], llm=llm, language="ko")
    assert "한계값은 45다." not in draft.body
    assert draft.removed[0]["verdict"] == "unchecked"


def test_too_long_article_is_shortened_once(paths):
    class Verbose(FakeLLM):
        def __call__(self, prompt, schema, label):
            payload = super().__call__(prompt, schema, label)
            if prompt.startswith("Write one"):
                payload["summary"] = [{"text": f"문장 {n}", "notes": [1]} for n in range(200)]
            return payload

    llm = Verbose()
    evidence = TopicEvidence(TOPIC.page, [Note(1, "f", "q", "c", "", "user", "s1", "durable")])
    draft = build_draft(TOPIC, evidence, other_pages=[], llm=llm, language="ko")
    assert llm.calls.count("wiki page") == 2
    assert draft.counts["claims"] == 5 and "문장 3" not in draft.body


def _draft(**counts: int) -> Draft:
    return Draft(TOPIC.page, "ko", "> 정의[^1]", ["packet:s1"], "d", "2026-12-18T00:00:00+00:00", {"claims": 10, "removed": 0, **counts}, [])


def test_hand_edits_and_unreliable_drafts_are_refused(paths):
    with pytest.raises(PublishRefused, match="failed the check"):
        plan_publish(paths, TOPIC, _draft(removed=4))
    publish(paths, TOPIC, _draft())
    log = (paths.wiki_root / "log.md").read_bytes()
    assert publish(paths, TOPIC, _draft())[1] is None  # nothing to write
    assert (paths.wiki_root / "log.md").read_bytes() == log
    page = paths.wiki_root / "마이크 앱.md"
    page.write_text(page.read_text(encoding="utf-8") + "내 메모\n", encoding="utf-8")
    with pytest.raises(PublishRefused, match="edited"):
        publish(paths, TOPIC, _draft())
    publish(paths, TOPIC, _draft(), overwrite_edits=True)
    assert "내 메모" not in page.read_text(encoding="utf-8")


def test_index_summary_of_a_long_definition_has_no_cut_footnote(paths):
    draft = _draft()
    draft.body = "> " + "긴 정의 " * 24 + "끝이다.[^1][^2]"
    publish(paths, TOPIC, draft)
    assert "[^" not in (paths.wiki_root / "index.md").read_text(encoding="utf-8")


def test_existing_page_is_only_replaced_when_listed(paths):
    topic = WikiTopic(page="Other", scope="s", terms=("xx",))
    with pytest.raises(PublishRefused, match="replaces"):
        plan_publish(paths, topic, _draft())


def test_link_update_by_acs_is_not_a_hand_edit(paths):
    first = _draft()
    first.body = "> 정의 [[Other]][^1]"
    publish(paths, TOPIC, first)
    publish(paths, WikiTopic(page="새 문서", scope="s", terms=("xx",), replaces=("Other",)), _draft())
    assert "[[새 문서]]" in (paths.wiki_root / "마이크 앱.md").read_text(encoding="utf-8")
    plan_publish(paths, TOPIC, first)


def test_failed_write_restores_the_wiki(paths, monkeypatch):
    before = {path.name: path.read_bytes() for path in paths.wiki_root.glob("*.md")}

    def broken(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("agent_context_substrate.wiki_publish.append_log_entry", broken)
    with pytest.raises(OSError):
        publish(paths, TOPIC, _draft())
    assert {path.name: path.read_bytes() for path in paths.wiki_root.glob("*.md")} == before


def test_sentence_updates_skip_compiled_pages(paths):
    save_topic(paths.wiki_root, TOPIC)
    assert compiled_page_covering(paths.wiki_root, "Old Mic") is None  # defined but not published yet
    publish(paths, TOPIC, _draft())
    operation = WikiPatchOperation(
        patch_id="p", candidate_id="c", target="Old Mic.md", operation="create_page", rationale="r",
        evidence=["packet:s1"], risk="low", diff={"before": "", "after": "# x"}, status="proposed",
    )
    result = apply_wiki_patch_proposal(
        proposal=WikiPatchProposal(proposal_id="x", packet_id="s1", operations=[operation], status="proposed"),
        wiki_root=paths.wiki_root, dry_run=False,
    )
    assert result.skipped_reasons == {"p": "covered by the compiled page 마이크 앱"}
    assert not (paths.wiki_root / "Old Mic.md").exists()


def test_broken_topics_file_does_not_stop_sentence_updates(paths):
    (paths.wiki_root / "_system").mkdir()
    (paths.wiki_root / "_system" / "topics.json").write_text("{", encoding="utf-8")
    assert compiled_page_covering(paths.wiki_root, "Old Mic") is None
    with pytest.raises(ValueError, match="not valid JSON"):
        load_topics(paths.wiki_root)


@pytest.mark.parametrize(
    "change", [{"page": "a/b"}, {"page": "index"}, {"scope": ""}, {"terms": []}, {"terms": ["a"]}, {"min_mentions": 0}]
)
def test_unusable_topics_are_rejected(change):
    with pytest.raises(ValueError):
        WikiTopic.from_dict({**TOPIC.to_dict(), **change})


def test_one_page_cannot_belong_to_two_topics(paths):
    save_topic(paths.wiki_root, TOPIC)
    with pytest.raises(ValueError, match="two topics"):
        save_topic(paths.wiki_root, WikiTopic(page="old_mic", scope="s", terms=("xx",)))


def test_acs_sessions_and_injected_text_are_not_evidence(paths):
    raw = _session(
        paths.project_root,
        "acs",
        [("user", "<context>마이크 마이크</context>"), ("user", "마이크 마이크 이야기"), ("user", "마이크 마이크 이야기")],
        cwd=str(paths.project_root),
    )
    assert [message.number for message in read_talk(raw, session="acs")] == [2]
    jobs = plan_reading(
        paths.project_root, [TOPIC], {TOPIC.page: TopicEvidence(TOPIC.page)}, safety=LLMInputSafetyOptions()
    )
    assert {job.session for job in jobs} == {"s1"}


def test_long_codex_prompt_goes_through_stdin(tmp_path):
    seen: dict[str, object] = {}

    def runner(command, **kwargs):
        seen.update(kwargs, last=command[-1])
        raise RuntimeError("stop")

    fake = tmp_path / "codex.exe"
    fake.write_text("", encoding="utf-8")
    runtime = CodexExecRuntime(codex_command=str(fake), project_root=tmp_path, runner=runner)
    prompt = "x" * (MAX_ARGUMENT_PROMPT_CHARS + 1)
    with pytest.raises(RuntimeError, match="stop"):
        runtime.run_structured(prompt=prompt, schema={"type": "object"}, schema_filename="s.json", error_label="w")
    assert seen["last"] == "-" and seen["input"] == prompt and "stdin" not in seen


def test_draft_survives_saving(paths):
    save_topic(paths.wiki_root, TOPIC)
    _run(paths, "--build", llm=FakeLLM())
    draft = load_draft(compile_dir_for(paths.project_root), TOPIC.page)
    assert draft is not None and draft.sources == ["packet:s1"] and draft.counts["removed"] == 0

def test_incremental_stop_resume_at_check_without_duplicate_publish(paths, monkeypatch, capsys):
    from agent_context_substrate.token_telemetry import TokenAttempt
    from agent_context_substrate.wiki_review_metrics import review_report

    config = paths.wiki_root.parent / "limits.json"
    config.write_text(json.dumps({"stage_input_tokens": {"wiki_check": 0}}), encoding="utf-8")
    monkeypatch.setenv("ACS_TOKEN_BUDGET_CONFIG", str(config))
    save_topic(paths.wiki_root, TOPIC)
    model = FakeLLM()

    def metered(prompt, schema, label):
        with TokenAttempt(provider="fake", model="test", prompt=prompt, label=label, schema=schema):
            return model(prompt, schema, label)

    assert _run(paths, "--build", "--incremental", llm=metered) == 1
    assert model.calls == ["wiki evidence", "wiki page"]
    assert _run(paths, "--publish", "--yes") == 1
    assert (paths.wiki_root / "Old Mic.md").exists()
    assert len(list((paths.data_dir / "wiki_compile/incremental").glob("*/pending.json"))) == 1
    config.write_text(json.dumps({"daily_input_tokens": 1000000}), encoding="utf-8")
    assert _run(paths, "--build", "--incremental", llm=metered) == 0
    assert model.calls == ["wiki evidence", "wiki page", "wiki check"]
    assert "writing_mode=resume" in capsys.readouterr().out
    assert _run(paths, "--publish") == 0
    assert "@@" in capsys.readouterr().out
    assert _run(paths, "--publish", "--yes") == 0
    log = (paths.wiki_root / "log.md").read_bytes()
    assert _run(paths, "--publish", "--yes") == 0
    assert log == (paths.wiki_root / "log.md").read_bytes()
    assert review_report(paths.project_root)["paths"]["compile"]["waiting"] == 0


def test_stale_draft_is_not_published_when_source_changes(paths):
    save_topic(paths.wiki_root, TOPIC)
    assert _run(paths, "--build", llm=FakeLLM()) == 0
    _session(paths.project_root, "s1", [("user", "마이크 마이크 새 원문")])
    assert _run(paths, "--publish", "--yes") == 1
    assert (paths.wiki_root / "Old Mic.md").exists()


def test_compile_check_retries_only_transient_error(paths):
    from agent_context_substrate.wiki_review_metrics import review_report

    save_topic(paths.wiki_root, TOPIC)
    model = FakeLLM()
    failures = []

    def transient(prompt, schema, label):
        if label == "wiki check" and not failures:
            failures.append(label)
            raise TimeoutError()
        return model(prompt, schema, label)

    assert _run(paths, "--build", llm=transient) == 0
    assert len(failures) == 1
    assert review_report(paths.project_root)["paths"]["compile"]["retry_count"] == 1


def test_incremental_changed_section_revalidates_and_preserves_siblings(paths):
    from agent_context_substrate.wiki_incremental import IncrementalWriter
    from copy import deepcopy

    ev = TopicEvidence(
        "Example",
        [Note(i, f"Fact {i}", f"Fact {i}", f"Fact {i}", "2026-01-01", "user", f"s{i}", "durable") for i in range(1, 4)],
    )

    def section(i, value):
        return {
            "heading": f"Part {i}",
            "blocks": [{"kind": "paragraph", "rows": [], "header": [], "sentences": [{"text": value, "notes": [i]}]}],
        }

    calls = []

    def call(prompt, schema, label):
        calls.append(prompt)
        if label == "wiki check":
            return {"results": [{"id": int(i), "verdict": "supported"} for i in re.findall(r"### (\d+)", prompt)]}
        if prompt.startswith("Rewrite only"):
            assert "Changed value" in prompt and "Fact 3" not in prompt
            return {"sections": [section(2, "Changed value")]}
        return {
            "definition": {"text": "Fact 1", "notes": [1]},
            "summary": [],
            "terms": [],
            "sections": [section(2, ev.notes[1].fact), section(3, "Fact 3")],
        }

    def build(previous=None, identity="modelA"):
        writer = IncrementalWriter(call, paths.data_dir, TOPIC, ev, identity=identity, language="en", other_pages=[])
        draft = build_draft(TOPIC, ev, other_pages=[], llm=writer, language="en", previous=previous)
        writer.finish(draft)
        return draft, writer.mode

    first, _ = build()
    ev = deepcopy(ev)
    ev.notes[1].fact = ev.notes[1].context = ev.notes[1].quote = "Changed value"
    second, mode = build(first)
    assert mode == "sections" and "Changed value" in second.body and "Fact 3" in second.body
    assert "Changed value" in calls[-1]
    assert build(second, "modelB")[1] == "full"
    ev.revision_events.append("withdrawal")
    assert build(second, "modelB")[1] == "full"
