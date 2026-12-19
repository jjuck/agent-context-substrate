from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_context_substrate.evidence import build_micro_evidence_bundle
from agent_context_substrate.llm_runtime import LLMInputSafetyOptions
from agent_context_substrate.long_conversation import long_conversation_evidence, request_size
from agent_context_substrate.summarizer_backends import CodexCliSummarizerBackend

LIMIT = 4_000
SAFETY = LLMInputSafetyOptions(max_input_chars=LIMIT)


def _evidence(count: int, *, extra: list[dict[str, object]] | None = None):
    messages = [
        {"id": n, "role": "user" if n % 2 else "assistant", "content": f"message {n} says " + f"word{n} " * 40}
        for n in range(1, count + 1)
    ]
    return build_micro_evidence_bundle(
        raw_bundle={"session": {"id": "s-long", "source": "codex", "title": "Long"}, "messages": [*messages, *(extra or [])]},
        micro_id="s-long-micro-1",
    )


class FakeLLM:
    """Notes one sentence per message; remembers what it was shown."""

    def __init__(self, fail_at: int | None = None) -> None:
        self.pieces: list[list[int]] = []
        self.fail_at = fail_at

    def __call__(self, prompt: str, schema: dict[str, object], name: str) -> dict[str, object]:
        if self.fail_at is not None and len(self.pieces) >= self.fail_at:
            raise RuntimeError("usage limit")
        before, piece = prompt.split("NOTES SO FAR\n", 1)[1].split("\n\nNEW PIECE\n", 1)
        ids = [item["id"] for item in json.loads(piece)]
        self.pieces.append(ids)
        new = [{"kind": "fact", "text": f"note {n}", "message_ids": [n]} for n in ids]
        return {"notes": [*json.loads(before), *new]}


def _run(evidence, llm, tmp_path: Path, safety: LLMInputSafetyOptions = SAFETY) -> dict[str, object]:
    return long_conversation_evidence(evidence, safety=safety, llm=llm, cache_dir=tmp_path)


def test_every_message_is_noted_or_shown_as_said(tmp_path: Path) -> None:
    llm = FakeLLM()
    result = _run(_evidence(40), llm, tmp_path)

    read = [n for piece in llm.pieces for n in piece]
    shown = [item["id"] for item in result["latest_messages"]]
    assert read == sorted(set(read))
    assert set(read) | set(shown) == set(range(1, 41))
    assert shown[-1] == 40
    assert request_size(result) <= LIMIT
    assert request_size(result["notes_on_earlier_messages"]) <= LIMIT // 4


def test_a_conversation_that_grew_only_has_its_new_pieces_read(tmp_path: Path) -> None:
    first, second = FakeLLM(), FakeLLM()
    _run(_evidence(40), first, tmp_path)
    _run(_evidence(41), second, tmp_path)
    assert len(second.pieces) <= 1

    third = FakeLLM()
    _run(_evidence(60), third, tmp_path)
    already = {n for piece in [*first.pieces, *second.pieces] for n in piece}
    assert third.pieces and not already & {n for piece in third.pieces for n in piece}


def test_an_interrupted_run_continues_where_it_stopped(tmp_path: Path) -> None:
    interrupted = FakeLLM(fail_at=2)
    with pytest.raises(RuntimeError):
        _run(_evidence(40), interrupted, tmp_path)
    resumed, whole = FakeLLM(), FakeLLM()
    _run(_evidence(40), resumed, tmp_path)
    _run(_evidence(40), whole, tmp_path / "other")
    assert interrupted.pieces + resumed.pieces == whole.pieces


def test_a_damaged_notes_file_is_read_again(tmp_path: Path) -> None:
    (tmp_path / "s-long.json").write_text("{not json", encoding="utf-8")
    llm = FakeLLM()
    _run(_evidence(40), llm, tmp_path)
    assert llm.pieces


def test_notes_must_name_a_message_that_was_read(tmp_path: Path) -> None:
    def llm(prompt: str, schema: dict[str, object], name: str) -> dict[str, object]:
        return {
            "notes": [
                {"kind": "decision", "text": "kept", "message_ids": [1, 999]},
                {"kind": "decision", "text": "invented", "message_ids": [999]},
                "not a note",
            ]
        }

    notes = _run(_evidence(20), llm, tmp_path)["notes_on_earlier_messages"]
    assert notes == [{"kind": "decision", "text": "kept", "message_ids": [1]}]


def test_decisions_outlive_facts_when_the_notes_are_too_long(tmp_path: Path) -> None:
    def llm(prompt: str, schema: dict[str, object], name: str) -> dict[str, object]:
        facts = [{"kind": "fact", "text": f"{n} " + "x" * 200, "message_ids": [1]} for n in range(20)]
        return {"notes": [{"kind": "decision", "text": "use plan B", "message_ids": [1]}, *facts]}

    notes = _run(_evidence(20), llm, tmp_path)["notes_on_earlier_messages"]
    assert notes[0]["text"] == "use plan B"
    assert request_size(notes) <= LIMIT // 4


def test_secrets_and_injected_context_are_not_sent(tmp_path: Path) -> None:
    prompts: list[str] = []
    fake = FakeLLM()

    def llm(prompt: str, schema: dict[str, object], name: str) -> dict[str, object]:
        prompts.append(prompt)
        return fake(prompt, schema, name)

    extra = [
        {"id": 101, "role": "user", "content": "# AGENTS.md instructions " + "rule " * 50},
        {"id": 102, "role": "user", "content": "mail admin@example.com with api_key=demo-value " + "z" * 9_000},
        {"id": 103, "role": "assistant", "content": "done " * 200},
        {"id": 104, "role": "user", "content": "and then? " * 100},
    ]
    result = _run(_evidence(10, extra=extra), llm, tmp_path)
    sent = "".join(prompts) + json.dumps(result)
    saved = (tmp_path / "s-long.json").read_text(encoding="utf-8")
    for text in (sent, saved):
        assert "admin@example.com" not in text
        assert "demo-value" not in text
        assert "AGENTS.md instructions" not in text
    assert "[...]" in sent  # the overlong message was shortened, not dropped


def test_only_a_question_still_waiting_for_an_answer_is_passed_on(tmp_path: Path) -> None:
    asked = [{"id": 101, "role": "user", "content": "Which port?"}]
    answered = [*asked, {"id": 102, "role": "assistant", "content": "Port 8080."}]
    assert _run(_evidence(20, extra=asked), FakeLLM(), tmp_path)["explicit_questions"] == ["Which port?"]
    assert _run(_evidence(20, extra=answered), FakeLLM(), tmp_path)["explicit_questions"] == []


def _summary(evidence) -> dict[str, object]:
    return {
        "micro_id": evidence.micro_id, "session_id": evidence.session_id, "message_ids": [],
        "recovery_summary": "r", "knowledge_summary": "k", "retrieval_summary": "q",
        "user_intent": None, "assistant_outcome": None,
        "decisions": [{"text": "from the first message", "evidence_message_ids": [1], "confidence": 0.9}],
        "claims": [
            {"text": "half real", "evidence_message_ids": [2, 999], "confidence": 0.9},
            {"text": "unproven", "evidence_message_ids": [999], "confidence": 0.9},
        ],
        "action_items": [], "open_questions": [], "files": [], "entities": [], "concepts": [],
        "metadata": {
            "mode": "codex-cli", "schema_version": "micro_summary_v2", "prompt_version": None, "model": None,
            "input_hash": "x", "created_at": "2026-01-01T00:00:00+00:00", "confidence": 0.9,
        },
        "provenance": None,
    }  # fmt: skip


@pytest.mark.parametrize(("count", "long"), [(2, False), (40, True)])
def test_backend_takes_notes_only_for_a_long_conversation(monkeypatch, tmp_path: Path, count: int, long: bool) -> None:
    evidence = _evidence(count)
    notes_llm = FakeLLM()
    summary_prompts: list[str] = []

    def run(self, prompt: str, schema: dict[str, object], name: str) -> dict[str, object]:
        if name == "conversation-notes":
            return notes_llm(prompt, schema, name)
        summary_prompts.append(prompt)
        return _summary(evidence)

    monkeypatch.setattr(CodexCliSummarizerBackend, "_run_structured", run)
    backend = CodexCliSummarizerBackend(project_root=tmp_path, llm_safety=LLMInputSafetyOptions(max_input_chars=6_000))
    summary = backend.summarize_micro(evidence, schema_version="micro_summary_v2")

    assert summary.metadata.mode == "codex-cli"  # one wrong message id does not cost the summary
    assert [(item.text, item.evidence_message_ids) for item in summary.claims] == [("half real", [2])]
    assert "llm_input_truncated" not in summary_prompts[0]
    assert bool(notes_llm.pieces) is long
    assert ("note 1" in summary_prompts[0]) is long
    if long:
        assert summary.message_ids == evidence.message_ids
        assert (tmp_path / "data" / "cache" / "conversation_notes" / "s-long.json").is_file()


def test_backend_falls_back_when_notes_fail(monkeypatch, tmp_path: Path) -> None:
    def run(self, prompt: str, schema: dict[str, object], name: str) -> dict[str, object]:
        raise RuntimeError("codex-cli summarizer failed with exit_code=1")

    monkeypatch.setattr(CodexCliSummarizerBackend, "_run_structured", run)
    summary = CodexCliSummarizerBackend(project_root=tmp_path, llm_safety=SAFETY).summarize_micro(
        _evidence(40), schema_version="micro_summary_v2"
    )
    assert summary.metadata.mode == "heuristic"
    assert summary.metadata.fallback_reason == "command_failed"
