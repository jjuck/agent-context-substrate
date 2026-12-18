from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from agent_context_substrate.codex_source import (
    build_codex_session_bundle,
    discover_codex_threads,
    export_codex_session_bundle,
    format_codex_provenance,
)


def _write_rollout(path: Path, events: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps({"timestamp": "2026-06-01T00:00:00Z", "payload": event}) + "\n" for event in events),
        encoding="utf-8",
    )


def _write_state(
    codex_home: Path,
    *,
    thread_id: str,
    rollout_path: Path,
    cwd: Path | None = None,
    title: str = "Codex rollout review",
    archived: int = 0,
) -> Path:
    state_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(state_path) as connection:
        connection.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT NOT NULL,
                created_at TEXT,
                updated_at TEXT,
                cwd TEXT,
                title TEXT,
                archived INTEGER
            )
            """
        )
        connection.execute(
            """
            INSERT INTO threads (id, rollout_path, created_at, updated_at, cwd, title, archived)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread_id,
                str(rollout_path),
                "2026-06-01T00:00:00Z",
                "2026-06-01T00:05:00Z",
                str(cwd or codex_home / "project"),
                title,
                archived,
            ),
        )
    return state_path


def test_discover_codex_threads_reads_state_db_rollout_paths(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "2026" / "06" / "01" / "rollout-thread-1.jsonl"
    _write_rollout(rollout_path, [{"type": "user_message", "message": "Please review this project"}])
    _write_state(codex_home, thread_id="thread-1", rollout_path=rollout_path)

    threads = discover_codex_threads(codex_home=codex_home)

    assert [thread.thread_id for thread in threads] == ["thread-1"]
    assert threads[0].rollout_path == rollout_path
    assert threads[0].title == "Codex rollout review"


def test_discover_codex_threads_merges_state_db_and_rollout_only_threads(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    db_rollout_path = codex_home / "sessions" / "2026" / "06" / "01" / "rollout-thread-1.jsonl"
    rollout_only_thread_id = "019ec59d-f820-7cc3-989f-37501a096c4d"
    rollout_only_path = (
        codex_home
        / "sessions"
        / "2026"
        / "06"
        / "14"
        / f"rollout-2026-06-14T201500Z-{rollout_only_thread_id}.jsonl"
    )
    _write_rollout(db_rollout_path, [{"type": "user_message", "message": "Known DB thread"}])
    _write_rollout(rollout_only_path, [{"type": "user_message", "message": "Recent rollout-only thread"}])
    _write_state(codex_home, thread_id="thread-1", rollout_path=db_rollout_path)

    threads = discover_codex_threads(codex_home=codex_home)

    assert {thread.thread_id for thread in threads} == {"thread-1", rollout_only_thread_id}
    assert {thread.rollout_path for thread in threads} == {db_rollout_path, rollout_only_path}


def test_build_codex_session_bundle_resolves_timestamp_rollout_suffix_without_state_row(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    thread_id = "019ec59d-f820-7cc3-989f-37501a096c4d"
    rollout_path = codex_home / "sessions" / "rollout-2026-06-14T201500Z-019ec59d-f820-7cc3-989f-37501a096c4d.jsonl"
    _write_rollout(
        rollout_path,
        [
            {"type": "user_message", "message": "Please finalize this latest Codex thread"},
            {"type": "agent_message", "message": "Finalized."},
        ],
    )

    bundle = build_codex_session_bundle(thread_id=thread_id, codex_home=codex_home)

    assert bundle.session_id == thread_id
    assert bundle.metadata["rollout_path"] == str(rollout_path)
    assert [message.role for message in bundle.messages] == ["user", "assistant"]
    assert "latest Codex thread" in bundle.messages[0].content


def test_discover_codex_threads_does_not_reintroduce_archived_state_threads_from_rollout_glob(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-thread-1.jsonl"
    _write_rollout(rollout_path, [{"type": "user_message", "message": "Archived thread"}])
    _write_state(codex_home, thread_id="thread-1", rollout_path=rollout_path, archived=1)

    assert discover_codex_threads(codex_home=codex_home) == []
    assert [thread.thread_id for thread in discover_codex_threads(codex_home=codex_home, include_archived=True)] == [
        "thread-1"
    ]


def test_discover_codex_threads_excludes_internal_summary_threads_from_state_db(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-summary-thread.jsonl"
    _write_rollout(
        rollout_path,
        [{"type": "user_message", "message": "Use this Agent Context Substrate summary input JSON: {}"}],
    )
    _write_state(
        codex_home,
        thread_id="summary-thread",
        rollout_path=rollout_path,
        title="Use this Agent Context Substrate summary input JSON: {}",
    )

    assert discover_codex_threads(codex_home=codex_home) == []


def test_discover_codex_threads_excludes_internal_summary_threads_from_rollout_glob(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / "rollout-summary-thread.jsonl"
    _write_rollout(
        rollout_path,
        [{"type": "user_message", "message": "Use this Agent Context Substrate summary input JSON: {}"}],
    )

    assert discover_codex_threads(codex_home=codex_home) == []


def test_discover_codex_threads_excludes_legacy_internal_summary_prompt(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-legacy-summary-thread.jsonl"
    legacy_prompt = "Read the Agent Context Substrate summary input JSON at C:/tmp/input.json."
    _write_rollout(rollout_path, [{"type": "user_message", "message": legacy_prompt}])
    _write_state(
        codex_home,
        thread_id="legacy-summary-thread",
        rollout_path=rollout_path,
        title=legacy_prompt,
    )

    assert discover_codex_threads(codex_home=codex_home) == []


def test_build_codex_session_bundle_filters_and_formats_messages(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-thread-1.jsonl"
    _write_rollout(
        rollout_path,
        [
            {"type": "session_meta", "id": "thread-1"},
            {"type": "message", "role": "system", "content": [{"text": "hidden system prompt"}]},
            {"type": "message", "role": "developer", "content": [{"text": "hidden developer prompt"}]},
            {"type": "reasoning", "summary": [{"text": "private chain of thought"}]},
            {"type": "token_count", "input_tokens": 10},
            {"type": "user_message", "message": "Implement Codex support"},
            {"type": "agent_message", "message": "I will inspect the repo.", "phase": "commentary"},
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "shell_command",
                "arguments": "{\"command\":\"rg Codex\"}",
            },
            {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "x" * 80,
            },
            {"type": "agent_message", "message": "Done."},
            {"type": "user_message", "message": "secret", "encrypted": True},
        ],
    )
    _write_state(codex_home, thread_id="thread-1", rollout_path=rollout_path)

    bundle = build_codex_session_bundle(
        thread_id="thread-1",
        codex_home=codex_home,
        max_tool_output_chars=24,
    )

    assert bundle.session_id == "thread-1"
    assert bundle.source == "codex"
    assert bundle.title == "Codex rollout review"
    assert [message.role for message in bundle.messages] == ["user", "assistant", "tool", "tool", "assistant"]
    assert [message.id for message in bundle.messages] == [6, 7, 8, 9, 10]
    contents = [message.content for message in bundle.messages]
    assert "Implement Codex support" in contents[0]
    assert "shell_command" in contents[2]
    assert contents[3].endswith("[truncated]")
    assert "private chain of thought" not in "\n".join(contents)
    assert "hidden developer prompt" not in "\n".join(contents)
    assert bundle.slice_start_message_id == 6
    assert bundle.slice_end_message_id == 10


def test_export_codex_session_bundle_preserves_codex_provenance(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    project_root = tmp_path / "project"
    codex_home.mkdir()
    rollout_path = codex_home / "sessions" / "rollout-thread-1.jsonl"
    _write_rollout(
        rollout_path,
        [
            {"type": "user_message", "message": "Find the bug"},
            {"type": "agent_message", "message": "The bug is fixed."},
        ],
    )
    _write_state(codex_home, thread_id="thread-1", rollout_path=rollout_path)
    bundle = build_codex_session_bundle(thread_id="thread-1", codex_home=codex_home)

    path = export_codex_session_bundle(bundle=bundle, project_root=project_root)

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert path == project_root / "data" / "exports" / "raw" / "codex" / "thread-1.json"
    assert payload["session"]["source"] == "codex"
    assert payload["session"]["provenance"] == "codex-thread:thread-1#messages=1,2"
    assert format_codex_provenance("thread-1", [1, 2]) == "codex-thread:thread-1#messages=1,2"


_INSTRUCTIONS = "# AGENTS.md instructions\n\n<INSTRUCTIONS>\nRun tests.\n</INSTRUCTIONS>"
_ENVIRONMENT = "<environment_context>\n<cwd>C:/repo</cwd>\n</environment_context>"


@pytest.mark.parametrize("context", [
    _INSTRUCTIONS,
    _INSTRUCTIONS + "\n" + _ENVIRONMENT,
    _INSTRUCTIONS.replace("instructions", "instructions for C:/repo"),
    _ENVIRONMENT,
])
def test_codex_excludes_injected_context_and_keeps_original_line_provenance(tmp_path: Path, context: str) -> None:
    path = tmp_path / "rollout.jsonl"
    _write_rollout(path, [
        {"type": "message", "role": "user", "content": [{"text": context}]},
        {"type": "message", "role": "user", "content": [{"text": "Fix the ACS hook."}]},
        {"type": "message", "role": "assistant", "content": [{"text": "The hook is fixed."}]},
    ])
    original = path.read_bytes()
    bundle = build_codex_session_bundle(thread_id="test", rollout_path=path)
    assert [m.content for m in bundle.messages] == ["Fix the ACS hook.", "The hook is fixed."]
    assert [m.id for m in bundle.messages] == [2, 3]
    assert bundle.metadata["excluded_context_message_ids"] == [1]
    assert bundle.to_raw_bundle()["session"]["excluded_context_message_ids"] == [1]
    assert bundle.metadata["provenance"] == "codex-thread:test#messages=2,3"
    assert path.read_bytes() == original


@pytest.mark.parametrize("user_text", [
    "Please edit AGENTS.md and explain <environment_context>.",
    "```markdown\n" + _INSTRUCTIONS + "\n```",
    _INSTRUCTIONS + "\nPlease explain these rules.",
    _ENVIRONMENT + "\nFix my environment.",
    _ENVIRONMENT + "\nCompare these environments.\n" + _ENVIRONMENT,
    _INSTRUCTIONS + "\nCompare these instructions.\n" + _INSTRUCTIONS,
    "# AGENTS.md instructions\n<INSTRUCTIONS>incomplete",
    "# AGENTS.md instructions<INSTRUCTIONS>Run tests.</INSTRUCTIONS>",
    "    <environment_context>indented code example</environment_context>",
])
def test_codex_preserves_user_requests_about_instructions(tmp_path: Path, user_text: str) -> None:
    path = tmp_path / "rollout.jsonl"
    _write_rollout(path, [{"type": "message", "role": "user", "content": [{"text": user_text}]}])
    bundle = build_codex_session_bundle(thread_id="test", rollout_path=path)
    assert [m.content for m in bundle.messages] == [user_text]


@pytest.mark.parametrize("event_first", [False, True])
@pytest.mark.parametrize("event", [
    {"type": "user_message", "message": _INSTRUCTIONS},
    {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"text": _INSTRUCTIONS}]}},
    {"type": "item_completed", "item": {"type": "userMessage", "content": [{"text": _INSTRUCTIONS}]}},
])
def test_codex_explicit_user_event_preserves_literal_context_envelope(tmp_path: Path, event: dict, event_first: bool) -> None:
    path = tmp_path / "rollout.jsonl"
    events = [
        {"type": "message", "role": "user", "content": [{"text": _INSTRUCTIONS}]},
        event,
    ]
    _write_rollout(path, list(reversed(events)) if event_first else events)
    bundle = build_codex_session_bundle(thread_id="test", rollout_path=path)
    assert any(m.metadata["codex_event_type"] == "message" and m.content == _INSTRUCTIONS for m in bundle.messages)
    assert "excluded_context_message_ids" not in bundle.metadata


def test_codex_preserves_envelope_text_with_image_attachment(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    _write_rollout(path, [{"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": _INSTRUCTIONS},
        {"type": "input_image", "image_url": "data:image/png;base64,test"},
    ]}])
    bundle = build_codex_session_bundle(thread_id="test", rollout_path=path)
    assert len(bundle.messages) == 1
    assert bundle.messages[0].content == _INSTRUCTIONS


_ZSTD_THREAD_ID = "019f9221-420e-7653-b43a-0252f5c85277"
_ZSTD_EVENTS = [
    {"type": "user_message", "message": "Summarize the 압축 rollout"},
    {"type": "agent_message", "message": "Done."},
]


def _rollout_bytes(events: list[dict[str, object]]) -> bytes:
    return "".join(
        json.dumps({"timestamp": "2026-06-01T00:00:00Z", "payload": event}, ensure_ascii=False) + "\n"
        for event in events
    ).encode("utf-8")


class _FakeZstandard:
    """Stands in for the `zstandard` package: the 'frame' is the magic number plus plain bytes."""

    class ZstdDecompressor:
        def stream_reader(self, handle, *, read_across_frames: bool = False, closefd: bool = True):
            import io

            data = handle.read()
            if closefd:
                handle.close()
            assert data[:4] == b"\x28\xb5\x2f\xfd"
            return io.BytesIO(data[4:])


def _block_stdlib_zstd(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "compression" or name.startswith("compression."):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)


def test_zstd_rollouts_are_discovered_and_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    _block_stdlib_zstd(monkeypatch)
    monkeypatch.setitem(sys.modules, "zstandard", _FakeZstandard)
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / "2026" / "07" / f"rollout-2026-07-24T12-18-00-{_ZSTD_THREAD_ID}.jsonl.zst"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_bytes(b"\x28\xb5\x2f\xfd" + _rollout_bytes(_ZSTD_EVENTS))

    threads = discover_codex_threads(codex_home=codex_home)
    bundle = build_codex_session_bundle(thread_id=_ZSTD_THREAD_ID, codex_home=codex_home)

    assert [(thread.thread_id, thread.title) for thread in threads] == [
        (_ZSTD_THREAD_ID, f"rollout-2026-07-24T12-18-00-{_ZSTD_THREAD_ID}")
    ]
    assert [message.role for message in bundle.messages] == ["user", "assistant"]
    assert "압축 rollout" in bundle.messages[0].content


def test_plain_rollout_wins_over_compressed_copy(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    plain = codex_home / "sessions" / f"rollout-2026-07-24T12-18-00-{_ZSTD_THREAD_ID}.jsonl"
    _write_rollout(plain, _ZSTD_EVENTS)
    plain.with_name(plain.name + ".zst").write_bytes(b"\x28\xb5\x2f\xfd" + b"not decodable here")

    threads = discover_codex_threads(codex_home=codex_home)

    assert [thread.rollout_path for thread in threads] == [plain]


def test_zstd_rollout_without_decoder_does_not_break_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from agent_context_substrate.codex_source import RolloutUnreadableError

    _block_stdlib_zstd(monkeypatch)
    monkeypatch.setitem(sys.modules, "zstandard", None)  # import raises ImportError
    codex_home = tmp_path / "codex"
    archived = codex_home / "archived_sessions" / f"rollout-2026-07-24T12-18-00-{_ZSTD_THREAD_ID}.jsonl.zst"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(b"\x28\xb5\x2f\xfd" + b"\xb5compressed")
    live = codex_home / "sessions" / "rollout-thread-1.jsonl"
    _write_rollout(live, [{"type": "user_message", "message": "Current thread"}])
    _write_state(codex_home, thread_id=_ZSTD_THREAD_ID, rollout_path=archived, archived=1)

    threads = discover_codex_threads(codex_home=codex_home, include_archived=True)

    assert {thread.thread_id for thread in threads} == {_ZSTD_THREAD_ID, "thread-1"}
    with pytest.raises(RolloutUnreadableError, match="zstandard"):
        build_codex_session_bundle(thread_id=_ZSTD_THREAD_ID, codex_home=codex_home)


def test_rollout_with_invalid_utf8_bytes_is_still_read(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / "rollout-thread-1.jsonl"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_bytes(b"\xb5 not json\n" + _rollout_bytes(_ZSTD_EVENTS))

    bundle = build_codex_session_bundle(thread_id="thread-1", codex_home=codex_home)

    assert [message.role for message in bundle.messages] == ["user", "assistant"]


def test_real_zstd_rollout_round_trip(tmp_path: Path) -> None:
    zstandard = pytest.importorskip("zstandard")
    codex_home = tmp_path / "codex"
    rollout_path = codex_home / "sessions" / f"rollout-2026-07-24T12-18-00-{_ZSTD_THREAD_ID}.jsonl.zst"
    rollout_path.parent.mkdir(parents=True)
    rollout_path.write_bytes(zstandard.ZstdCompressor().compress(_rollout_bytes(_ZSTD_EVENTS)))

    bundle = build_codex_session_bundle(thread_id=_ZSTD_THREAD_ID, codex_home=codex_home)

    assert "압축 rollout" in bundle.messages[0].content
