from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import IO, Any, Iterable
import io
import json
import os
import re
import sqlite3

from .safe_paths import recorded_workspace_path, safe_child_path
from .session_bundle import SessionBundle, SessionMessage


DEFAULT_MAX_TOOL_OUTPUT_CHARS = 12_000
# Codex stores older and archived rollouts as zstd-compressed `rollout-*.jsonl.zst`.
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ROLLOUT_SUFFIXES = (".jsonl", ".jsonl.zst")
_SENSITIVE_KEY_RE = re.compile(r"(?i)(api[_-]?key|authorization|bearer|password|secret|token)\s*[:=]\s*([^\s,\"]+)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UUID_THREAD_ID_SUFFIX_RE = re.compile(
    r"(?i)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)
_INTERNAL_CODEX_SUMMARY_PROMPT_PREFIXES = (
    "Use this Agent Context Substrate summary input JSON:",
    "Read the Agent Context Substrate summary input JSON at ",
)
_INJECTED_USER_CONTEXT_RE = re.compile(
    r"(?:# AGENTS\.md instructions(?: for [^\r\n]+)?[ \t]*\r?\n\s*"
    r"<INSTRUCTIONS>(?:(?!</INSTRUCTIONS>).)*</INSTRUCTIONS>\s*"
    r"(?:<environment_context>(?:(?!</environment_context>).)*</environment_context>)?"
    r"|<environment_context>(?:(?!</environment_context>).)*</environment_context>)",
    re.DOTALL,
)
_USER_QUESTION_REPLY_TAG = "send_user_message_question_reply"


@dataclass(frozen=True)
class CodexThreadRecord:
    thread_id: str
    rollout_path: Path
    created_at: str | None = None
    updated_at: str | None = None
    cwd: str | None = None
    title: str | None = None
    archived: bool = False

    @property
    def fingerprint(self) -> dict[str, int | str]:
        stat = self.rollout_path.stat()
        return {
            "thread_id": self.thread_id,
            "rollout_path": str(self.rollout_path),
            "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size,
        }


def resolve_codex_home(codex_home: Path | str | None = None) -> Path:
    if codex_home is not None:
        return Path(codex_home).expanduser()
    value = os.environ.get("CODEX_HOME")
    if value:
        return Path(value).expanduser()
    home = Path(os.environ.get("HOME") or str(Path.home())).expanduser()
    return home / ".codex"


def discover_codex_threads(
    *, codex_home: Path | str | None = None, include_archived: bool = False, thread_id: str | None = None,
) -> list[CodexThreadRecord]:
    root = resolve_codex_home(codex_home)
    state_records = _discover_threads_from_state_db(root, include_archived=True, thread_id=thread_id)
    if include_archived:
        visible_state_records = state_records
        archived_thread_ids: set[str] = set()
    else:
        archived_thread_ids = {record.thread_id for record in state_records if record.archived}
        visible_state_records = [record for record in state_records if not record.archived]
    if thread_id is not None and state_records:
        return visible_state_records
    # A rotated filename can end in a second UUID. Never surface that suffix
    # as another session or let it bypass an archived row.
    known_paths = {record.rollout_path.resolve() for record in state_records}
    rollout_records = [
        record for record in _discover_threads_from_rollout_glob(root, known_paths, selected=thread_id)
        if record.thread_id not in archived_thread_ids
    ]
    records = _merge_thread_records(
        rollout_records,
        visible_state_records,
    )
    return sorted(records, key=lambda record: record.rollout_path.stat().st_mtime, reverse=True)


class CodexWorkspaceMismatch(ValueError):
    """Do not disclose an excluded session's path or identifiers in diagnostic logs."""

    exit_code = 77
    marker = "ACS_CODEX_WORKSPACE_EXCLUDED"

    def __init__(self) -> None:
        super().__init__("Codex rollout ownership or workspace could not be verified")

    @classmethod
    def reported(cls, returncode: int, stderr: str) -> bool:
        return returncode == cls.exit_code and stderr.strip() == cls.marker


def verified_rollout_workspace(record: CodexThreadRecord, allowed: Callable[[object], bool]) -> str:
    """Only the selected rollout can vouch for its original workspace."""
    header = _read_rollout_session_meta(record.rollout_path, require_readable=True)
    cwd = header.get("cwd")
    if header.get("id") != record.thread_id or not isinstance(cwd, str) or not allowed(cwd):
        raise CodexWorkspaceMismatch()
    return cwd


def build_codex_session_bundle(
    *,
    thread_id: str,
    codex_home: Path | str | None = None,
    rollout_path: Path | str | None = None,
    max_tool_output_chars: int = DEFAULT_MAX_TOOL_OUTPUT_CHARS,
    workspace_allowed: Callable[[object], bool] | None = None,
) -> SessionBundle:
    record = _resolve_thread_record(thread_id=thread_id, codex_home=codex_home, rollout_path=rollout_path)
    workspace = verified_rollout_workspace(record, workspace_allowed) if workspace_allowed else _original_workspace(record)
    # Codex also encodes injected workspace instructions with role=user. Explicit
    # user events disambiguate literal requests containing the same envelope.
    authored_user_texts: set[str] = set()
    context_candidates: dict[int, str] = {}
    reply_candidates: list[tuple[SessionMessage, str]] = []
    messages: list[SessionMessage] = []
    for line_number, timestamp, payload in _iter_rollout_payloads(
        record.rollout_path, workspace_allowed=workspace_allowed, thread_id=thread_id,
    ):
        authored_text = _authored_user_text(payload)
        if authored_text is not None:
            authored_user_texts.add(authored_text)
        message = _message_from_payload(
            line_number=line_number,
            timestamp=timestamp,
            payload=payload,
            max_tool_output_chars=max_tool_output_chars,
        )
        if message is not None:
            messages.append(message)
            if (payload.get("type") == "message" and payload.get("role") == "user"
                    and _is_text_only_content(payload.get("content"))):
                text = _flatten_content(payload.get("content"))
                stripped = text.rstrip()
                if _INJECTED_USER_CONTEXT_RE.fullmatch(stripped):
                    context_candidates[line_number] = text
                elif (
                    stripped.startswith((f"<{_USER_QUESTION_REPLY_TAG}>\n", f"<{_USER_QUESTION_REPLY_TAG}>\r\n"))
                    and stripped.endswith(f"\n</{_USER_QUESTION_REPLY_TAG}>")
                ):
                    reply_candidates.append((message, text))

    # The wrapper alone can appear in model input. A separate user event
    # corroborates the exact original text before redaction.
    for message, text in reply_candidates:
        if text in authored_user_texts:
            message.metadata["authenticated_user_reply"] = True

    context_message_ids = [line for line, text in context_candidates.items() if text not in authored_user_texts]
    excluded = set(context_message_ids)
    messages = [message for message in messages if message.id not in excluded]

    message_ids = [message.id for message in messages]
    metadata: dict[str, Any] = {
        "rollout_path": str(record.rollout_path),
        "provenance": format_codex_provenance(thread_id, message_ids),
    }
    if context_message_ids:
        metadata["excluded_context_message_ids"] = context_message_ids
    if workspace:
        metadata["cwd"] = workspace
    return SessionBundle(
        session_id=thread_id,
        source="codex",
        title=record.title,
        started_at=record.created_at,
        ended_at=record.updated_at,
        messages=messages,
        slice_start_message_id=(message_ids[0] if message_ids else None),
        slice_end_message_id=(message_ids[-1] if message_ids else None),
        metadata=metadata,
    )


def _authored_user_text(payload: dict[str, Any]) -> str | None:
    if _is_encrypted_payload(payload):
        return None
    if payload.get("type") == "user_message":
        return str(payload.get("message") or "")
    if payload.get("type") == "item_completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") in {"UserMessage", "userMessage"}:
            return _flatten_content(item.get("content"))
    return None


def _is_text_only_content(content: Any) -> bool:
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return bool(content) and all(_is_text_only_content(item) for item in content)
    return (isinstance(content, dict) and content.get("type") in {None, "text", "input_text"}
            and isinstance(content.get("text"), str))


def export_codex_session_bundle(*, bundle: SessionBundle, project_root: Path | str) -> Path:
    export_dir = Path(project_root) / "data" / "exports" / "raw" / "codex"
    export_dir.mkdir(parents=True, exist_ok=True)
    output_path = safe_child_path(export_dir, bundle.session_id, ".json", label="codex thread id")
    output_path.write_text(
        json.dumps(bundle.to_raw_bundle(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return output_path


def format_codex_provenance(thread_id: str, message_ids: Iterable[int]) -> str:
    ids = ",".join(str(message_id) for message_id in message_ids)
    return f"codex-thread:{thread_id}#messages={ids}"


def codex_hook_support_status(*, codex_home: Path | str | None = None) -> str:
    """Return current local hook capability for Codex plugins.

    Codex documents plugin-bundled lifecycle hooks, including Stop hooks. ACS
    keeps hooks out of the manifest for local validator compatibility and ships
    the default hook under hooks/hooks.json.
    """

    return "supported"


def codex_installed_hook_status(*, codex_home: Path | str | None = None) -> str:
    root = resolve_codex_home(codex_home)
    plugin_root = root / "plugins" / "agent-context-substrate"
    if (plugin_root / "hooks" / "hooks.json").is_file() and (
        plugin_root / "hooks" / "codex_stop_finalize.py"
    ).is_file():
        return "installed"
    return "not-installed"


def _resolve_thread_record(
    *,
    thread_id: str,
    codex_home: Path | str | None,
    rollout_path: Path | str | None,
) -> CodexThreadRecord:
    if rollout_path is not None:
        return CodexThreadRecord(thread_id=thread_id, rollout_path=Path(rollout_path).expanduser())
    for record in discover_codex_threads(codex_home=codex_home, include_archived=True, thread_id=thread_id):
        if record.thread_id == thread_id:
            return record
    fallback = _find_rollout_path_by_thread_id(resolve_codex_home(codex_home), thread_id=thread_id)
    if fallback is not None:
        return CodexThreadRecord(thread_id=thread_id, rollout_path=fallback, title=_rollout_stem(fallback))
    raise KeyError(f"Codex thread not found: {thread_id}")


def _discover_threads_from_state_db(
    root: Path, *, include_archived: bool, thread_id: str | None = None,
) -> list[CodexThreadRecord]:
    state_path = root / "state_5.sqlite"
    if not state_path.exists():
        return []
    try:
        uri = state_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='threads'"
            ).fetchone()
            if table is None:
                return []
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(threads)").fetchall()}
            required = {"id", "rollout_path"}
            if not required.issubset(columns):
                return []
            optional = [
                column
                for column in ["created_at", "updated_at", "cwd", "title", "archived"]
                if column in columns
            ]
            query_columns = ["id", "rollout_path", *optional]
            order_columns = [column for column in ["updated_at", "created_at", "id"] if column in columns]
            order_sql = ", ".join(order_columns) if order_columns else "id"
            predicate = " WHERE id=? COLLATE BINARY" if thread_id is not None else ""
            rows = connection.execute(
                f"SELECT {', '.join(query_columns)} FROM threads{predicate} ORDER BY {order_sql} DESC",
                (thread_id,) if thread_id is not None else (),
            ).fetchall()
    except sqlite3.Error:
        return []

    records: list[CodexThreadRecord] = []
    for row in rows:
        archived = bool(int(row["archived"])) if "archived" in row.keys() and row["archived"] is not None else False
        if archived and not include_archived:
            continue
        rollout = Path(str(row["rollout_path"])).expanduser()
        if not rollout.is_absolute():
            rollout = root / rollout
        # Codex can compress a rollout without updating the threads table.
        # Preserve the row (especially cwd, timestamps and archived flag).
        if not rollout.is_file() and rollout.name.endswith(".jsonl"):
            compressed = rollout.with_name(rollout.name + ".zst")
            if compressed.is_file() and not compressed.is_symlink():
                rollout = compressed
        if not rollout.is_file():
            continue
        record = CodexThreadRecord(
            thread_id=str(row["id"]),
            rollout_path=rollout,
            created_at=_optional_row_str(row, "created_at"),
            updated_at=_optional_row_str(row, "updated_at"),
            cwd=_optional_row_str(row, "cwd"),
            title=_optional_row_str(row, "title"),
            archived=archived,
        )
        if not _is_internal_summary_thread(record):
            records.append(record)
    return records


def _discover_threads_from_rollout_glob(
    root: Path, known_paths: set[Path], *, selected: str | None = None,
) -> list[CodexThreadRecord]:
    session_root = root / "sessions"
    records: list[CodexThreadRecord] = []
    if not session_root.exists():
        return records
    files = _rollout_files(session_root)
    if selected is not None:
        files = [path for path in files if selected in path.name]
    for path in sorted(files, key=lambda item: item.stat().st_mtime, reverse=True):
        if path.resolve() in known_paths:
            continue
        thread_id = _thread_id_from_rollout_path(path)
        if not thread_id or (selected is not None and thread_id != selected):
            continue
        record = CodexThreadRecord(
            thread_id=thread_id,
            rollout_path=path,
            updated_at=None,
            title=_rollout_stem(path),
        )
        if not _is_internal_summary_thread(record):
            records.append(record)
    return records


def _merge_thread_records(*groups: list[CodexThreadRecord]) -> list[CodexThreadRecord]:
    merged: dict[str, CodexThreadRecord] = {}
    for group in groups:
        for record in group:
            merged[record.thread_id] = record
    return list(merged.values())


def _find_rollout_path_by_thread_id(root: Path, *, thread_id: str) -> Path | None:
    session_root = root / "sessions"
    if not session_root.exists():
        return None
    matches = [
        path
        for path in _rollout_files(session_root, pattern=f"rollout-*{thread_id}.jsonl*")
        if _thread_id_from_rollout_path(path) == thread_id
    ]
    if not matches:
        return None
    return max(matches, key=lambda path: path.stat().st_mtime)


def _rollout_files(session_root: Path, *, pattern: str = "rollout-*.jsonl*") -> list[Path]:
    """Rollout files, plain or zstd-compressed; a plain copy wins over a compressed one."""

    found = [path for path in session_root.rglob(pattern) if path.name.endswith(_ROLLOUT_SUFFIXES)]
    plain = {path.with_name(path.name + ".zst") for path in found if path.name.endswith(".jsonl")}
    return [path for path in found if path not in plain]


def _rollout_stem(path: Path) -> str:
    name = path.name
    for suffix in (".jsonl.zst", ".jsonl"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return path.stem


def _read_rollout_session_meta(path: Path, *, require_readable: bool = False) -> dict[str, Any]:
    try:
        with _open_rollout_text(path) as stream:
            header = json.loads(stream.readline(1024 * 1024))
    except OSError:
        if require_readable:
            raise
        return {}
    except ValueError:
        return {}
    meta = header.get("payload") if isinstance(header, dict) and header.get("type") == "session_meta" else None
    return meta if isinstance(meta, dict) else {}


def _workspace_components(value: object) -> tuple[str, ...]:
    path = recorded_workspace_path(value)
    if path is None:
        return ()
    return ("windows" if isinstance(path, PureWindowsPath) else "posix", *path.parts)


def _original_workspace(record: CodexThreadRecord) -> str | None:
    """Keep the spelling from the matching rollout when an index has folded its case."""
    meta = _read_rollout_session_meta(record.rollout_path)
    if meta.get("id") != record.thread_id:
        return record.cwd
    original = meta.get("cwd")
    original_parts = _workspace_components(original)
    if not original_parts:
        return record.cwd
    indexed_parts = _workspace_components(record.cwd)
    # Only repair spelling here. Recovery must still compare POSIX paths
    # case-sensitively, and a genuinely different indexed cwd retains precedence.
    if indexed_parts and tuple(part.lower() for part in indexed_parts) != tuple(
        part.lower() for part in original_parts
    ):
        return record.cwd
    return original


def _thread_id_from_rollout_path(path: Path) -> str | None:
    stem = _rollout_stem(path)
    suffix = stem.removeprefix("rollout-")
    match = _UUID_THREAD_ID_SUFFIX_RE.search(suffix)
    if match is not None:
        earlier = _UUID_THREAD_ID_SUFFIX_RE.search(suffix[:match.start()].removesuffix("-"))
        if earlier:
            # Without the DB, only trust one of the filename IDs confirmed
            # by the session header. Never guess a rotated file's owner.
            meta = _read_rollout_session_meta(path)
            if meta.get("id") in (earlier.group(1), match.group(1)):
                return meta["id"]
            return None
        return match.group(1)
    return suffix


def _optional_row_str(row: sqlite3.Row, key: str) -> str | None:
    if key not in row.keys() or row[key] is None:
        return None
    return str(row[key])


def _is_internal_summary_thread(record: CodexThreadRecord) -> bool:
    if _looks_like_internal_summary_prompt(record.title):
        return True
    return _rollout_looks_like_internal_summary_prompt(record.rollout_path)


def _rollout_looks_like_internal_summary_prompt(path: Path) -> bool:
    try:
        payloads = _iter_rollout_payloads(path)
        for _, _, payload in payloads:
            prompt_text = _prompt_text_from_payload(payload)
            if prompt_text is not None:
                return _looks_like_internal_summary_prompt(prompt_text)
    except OSError:
        return False
    return False


def _prompt_text_from_payload(payload: dict[str, Any]) -> str | None:
    event_type = str(payload.get("type") or "")
    if event_type == "user_message" and isinstance(payload.get("message"), str):
        return str(payload["message"])
    if event_type == "message" and payload.get("role") == "user":
        content = payload.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                str(item.get("text"))
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            return "\n".join(parts) if parts else None
    return None


def _looks_like_internal_summary_prompt(value: str | None) -> bool:
    return bool(value and value.startswith(_INTERNAL_CODEX_SUMMARY_PROMPT_PREFIXES))


class RolloutUnreadableError(OSError):
    """A rollout exists but cannot be decoded here (e.g. zstd without a decoder)."""


def _open_rollout_text(path: Path) -> IO[str]:
    """Open a rollout as UTF-8 text, transparently decompressing zstd rollouts."""

    path = Path(path)
    with path.open("rb") as probe:
        magic = probe.read(len(_ZSTD_MAGIC))
    if magic != _ZSTD_MAGIC:
        return path.open("r", encoding="utf-8", errors="replace")
    return io.TextIOWrapper(_open_zstd_binary(path), encoding="utf-8", errors="replace")


def _open_zstd_binary(path: Path) -> IO[bytes]:
    try:
        from compression import zstd  # type: ignore[import-not-found]  # Python 3.14+
    except ImportError:
        pass
    else:
        return zstd.open(path, "rb")
    try:
        import zstandard  # type: ignore[import-not-found]
    except ImportError:
        raise RolloutUnreadableError(
            f"Codex rollout {path} is zstd-compressed; install the 'zstandard' package "
            "(python -m pip install zstandard) or use Python 3.14+ to read it"
        ) from None
    handle = path.open("rb")
    return zstandard.ZstdDecompressor().stream_reader(handle, read_across_frames=True, closefd=True)


def _iter_rollout_payloads(
    path: Path, *, workspace_allowed: Callable[[object], bool] | None = None, thread_id: str | None = None,
) -> Iterable[tuple[int, str | None, dict[str, Any]]]:
    with _open_rollout_text(path) as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            payload = record.get("payload", record)
            if workspace_allowed:
                # A session resumed in a different folder still exports as one
                # unit. Reject the whole bundle before writing any of its text.
                if record.get("type") == "session_meta" and (
                    not isinstance(payload, dict) or payload.get("id") != thread_id
                    or not workspace_allowed(payload.get("cwd"))
                ):
                    raise CodexWorkspaceMismatch()
                if record.get("type") == "turn_context" and (
                    not isinstance(payload, dict) or ("cwd" in payload and not workspace_allowed(payload["cwd"]))
                ):
                    raise CodexWorkspaceMismatch()
            if not isinstance(payload, dict):
                continue
            timestamp = record.get("timestamp") if isinstance(record, dict) else None
            yield line_number, (str(timestamp) if timestamp is not None else None), payload


def _message_from_payload(
    *,
    line_number: int,
    timestamp: str | None,
    payload: dict[str, Any],
    max_tool_output_chars: int,
) -> SessionMessage | None:
    if _is_encrypted_payload(payload):
        return None
    event_type = str(payload.get("type") or "")
    metadata: dict[str, Any] = {
        "codex_event_type": event_type,
        "rollout_line": line_number,
    }
    if timestamp is not None:
        metadata["timestamp"] = timestamp

    if event_type == "user_message":
        return SessionMessage(
            id=line_number,
            role="user",
            content=_redact_text(str(payload.get("message") or "")),
            metadata=metadata,
        )
    if event_type == "agent_message":
        phase = payload.get("phase")
        if phase is not None:
            metadata["phase"] = str(phase)
        return SessionMessage(
            id=line_number,
            role="assistant",
            content=_redact_text(str(payload.get("message") or "")),
            metadata=metadata,
        )
    if event_type == "function_call":
        name = str(payload.get("name") or "function_call")
        call_id = str(payload.get("call_id") or "")
        arguments = _jsonish(payload.get("arguments", ""))
        metadata.update({"tool_name": name, "call_id": call_id})
        return SessionMessage(
            id=line_number,
            role="tool",
            content=_redact_text(f"function_call name={name} call_id={call_id} arguments={arguments}"),
            metadata=metadata,
        )
    if event_type == "custom_tool_call_output":
        # Only import textual process results. Other blocks may contain images,
        # unrelated snippets or untrusted quoted examples of passing tests.
        blocks = payload.get("output")
        outputs = []
        failed = False
        for block in blocks if isinstance(blocks, list) else [blocks]:
            if isinstance(block, dict) and block.get("type") in {"input_text", "text", "output_text"}:
                if _is_encrypted_payload(block):
                    continue
                block = block.get("text")
            if not isinstance(block, str):
                continue
            try:
                result = json.loads(block)
            except (ValueError, RecursionError):
                continue
            if (not isinstance(result, dict) or _is_encrypted_payload(result)
                    or type(result.get("exit_code")) is not int or not isinstance(result.get("output"), str)):
                continue
            failed |= result["exit_code"] != 0
            outputs.append(result["output"])
        if not outputs:
            return None
        # An unsuccessful process (for instance a search with no matches)
        # cannot by itself establish a blocked task or a passing check.
        metadata.update(call_id=str(payload.get("call_id") or ""),
                        tool_name="unsuccessful_process" if failed else "custom_process")
        return SessionMessage(
            id=line_number, role="tool",
            content=_truncate_tool_text(_redact_text("\n".join(outputs)), max_chars=max_tool_output_chars),
            metadata=metadata,
        )
    if event_type == "function_call_output":
        call_id = str(payload.get("call_id") or "")
        metadata["call_id"] = call_id
        return SessionMessage(
            id=line_number,
            role="tool",
            content=_truncate_tool_text(_redact_text(str(payload.get("output") or "")), max_chars=max_tool_output_chars),
            metadata=metadata,
        )
    if event_type == "message":
        role = str(payload.get("role") or "")
        if role in {"system", "developer"}:
            return None
        if role in {"user", "assistant", "tool"}:
            phase = payload.get("phase")
            if role == "assistant" and isinstance(phase, str):
                metadata["phase"] = phase
            return SessionMessage(
                id=line_number,
                role=role,
                content=_redact_text(_flatten_content(payload.get("content"))),
                metadata=metadata,
            )
    return None


def _is_encrypted_payload(payload: dict[str, Any]) -> bool:
    if payload.get("encrypted") is True:
        return True
    return any(key in payload for key in ("encrypted_content", "ciphertext"))


def _flatten_content(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        pieces: list[str] = []
        for item in value:
            if isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if text is not None:
                    pieces.append(str(text))
            else:
                pieces.append(str(item))
        return "\n".join(piece for piece in pieces if piece)
    if isinstance(value, dict):
        text = value.get("text") or value.get("content")
        if text is not None:
            return str(text)
    return str(value)


def _jsonish(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _redact_text(value: str) -> str:
    redacted = _SENSITIVE_KEY_RE.sub(r"\1=[REDACTED]", value)
    return _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)


def _truncate_tool_text(value: str, *, max_chars: int) -> str:
    if max_chars <= 0 or len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "\n[truncated]"
