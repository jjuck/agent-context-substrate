"""Read-only views of on-disk wiki proposals and compile review records."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from difflib import unified_diff
import json
import os
from pathlib import Path
import re
from typing import Any

from .artifact_archive import ARCHIVE_READ_ERRORS, archive_path_for, read_artifact_text
from .paths import HarnessPaths
from .safe_paths import safe_wiki_target_path
from .ui_safe import check, mask
from .wiki_evidence import page_id
from .wiki_pages import is_durable_wiki_page
from .wiki_patches import WikiPatchOperation
from .wiki_publish import _relink
from .wiki_review import correction_impacts
from .wiki_topics import TOPICS_FILE, WikiTopic, load_topics, page_key


_REF = re.compile(r"[\w-]+:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}(?:#[A-Za-z0-9_.=,-]+)?", re.ASCII)
_MESSAGE_REF = re.compile(
    r"(session|codex-thread|claude-session|hermes-session):([A-Za-z0-9][A-Za-z0-9_.-]{0,127})"
    r"#messages?=([0-9]{1,20}(?:,[0-9]{1,20})*)"
)
_EXPORT_DIRS = {"codex-thread": "raw/codex", "claude-session": "raw/claude", "hermes-session": ""}


@dataclass
class _Review:
    id: str
    title: str
    status: str
    target: str = ""
    operation: WikiPatchOperation | None = None
    compile_record: dict[str, Any] = field(default_factory=dict)
    correction: dict[str, Any] = field(default_factory=dict)


def _objects(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _strings(value: object) -> list[str]:
    return [entry for entry in value if isinstance(entry, str)] if isinstance(value, list) else []


def _text(path: Path, base: Path) -> str:
    try:
        path = check(path, base)
        return path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    except (OSError, UnicodeError, ValueError):
        return ""


def _json_object(path: Path, root: Path) -> dict[str, Any]:
    try:
        return _object(json.loads(_text(path, root)))
    except ValueError:
        return {}


def _jsonl_objects(path: Path, root: Path) -> Iterator[dict[str, Any]]:
    for line in _text(path, root).splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


def _records(root: Path, directory: str) -> Iterator[dict[str, Any]]:
    try:
        paths = sorted(check(root / "data" / directory, root).glob("*.json"))
    except (OSError, ValueError):
        return
    for path in paths:
        if record := _json_object(path, root):
            yield record


def _patch_rows(root: Path, wiki: Path) -> Iterator[_Review]:
    history = {
        (str(row.get("patch_id")), str(row.get("target"))): row
        for row in _jsonl_objects(root / "data/wiki_patches/applied.jsonl", root)
        if row.get("patch_id") and row.get("target")
    }
    for proposal in _records(root, "wiki_patches"):
        for raw in _objects(proposal.get("operations")):
            try:
                op = WikiPatchOperation.from_dict(raw)
            except (KeyError, TypeError, ValueError):
                continue
            if not _wiki_target(op.target, wiki):
                continue
            applied = history.pop((op.patch_id, op.target), None)
            yield _Review(op.patch_id, op.target, "applied" if applied else op.status, op.target, op)
    for patch_id, target in history:
        if _wiki_target(target, wiki):
            yield _Review(patch_id, target, "applied", target)


def _topics(wiki: Path) -> list[WikiTopic]:
    try:
        check(wiki / TOPICS_FILE, wiki)
        return load_topics(wiki)
    except (OSError, ValueError):
        return []


def _compile_rows(root: Path, wiki: Path) -> Iterator[_Review]:
    drafts = {row["page"]: row for row in _records(root, "wiki_compile/drafts") if _page_name(row.get("page"))}
    issues = {row["page"]: row for row in _records(root, "wiki_compile/issues") if _page_name(row.get("page"))}
    events = {
        row["item_id"]: row
        for row in _jsonl_objects(root / "data/wiki_review/events.jsonl", root)
        if row.get("path_kind") == "compile" and isinstance(row.get("item_id"), str)
    }
    for page in sorted(drafts.keys() | issues.keys() | {topic.page for topic in _topics(wiki)}):
        draft = drafts.get(page, {})
        issue = issues.get(page, {})
        event = events.get(page_id(page), {})
        if issue and issue.get("status") != "resolved":
            status = str(issue.get("status") or "waiting")
        elif draft.get("removed"):
            status = "pending"
        elif event.get("status") == "waiting":
            status = "waiting"
        else:
            continue
        yield _Review(
            f"compile:{page_id(page)}",
            page,
            status,
            compile_record={"draft": draft, "issue": issue, "event": event},
        )


def _page_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith(".")
        and not re.search(r'[<>:"/\\|?*#^\[\]\x00-\x1f]', value)
    )


def _wiki_target(target: str, wiki: Path) -> Path | None:
    path = wiki / target
    try:
        check(path, wiki)
        return safe_wiki_target_path(wiki_root=wiki, target=target)
    except (OSError, ValueError):
        return None


def _allowed(path: Path, base: Path) -> bool:
    try:
        check(path, base)
        return True
    except (OSError, ValueError):
        return False


def _wiki_pages(wiki: Path) -> Iterator[Path]:
    if not _allowed(wiki, wiki):
        return
    for directory, folders, files in os.walk(wiki):
        folder = Path(directory)
        folders[:] = sorted(name for name in folders if _allowed(folder / name, wiki))
        for name in sorted(files):
            path = folder / name
            try:
                if path.suffix == ".md" and is_durable_wiki_page(check(path, wiki), wiki):
                    yield path
            except (OSError, ValueError):
                continue


def _correction_rows(root: Path, wiki: Path) -> Iterator[_Review]:
    try:
        impacts = correction_impacts(
            HarnessPaths(project_root=root, wiki_root=wiki),
            pages=_wiki_pages(wiki),
            allow_path=_allowed,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return
    for impact in impacts:
        path = Path(impact["page"])
        if not path.is_relative_to(wiki):
            continue
        target = path.relative_to(wiki).as_posix()
        yield _Review(
            f"correction:{impact['event_id']}:{page_id(target)}",
            path.stem,
            "pending",
            target,
            correction=impact,
        )


def _compile_targets(wiki: Path, page: str) -> tuple[Path | None, list[str]]:
    key = page_key(page)
    topic = next((topic for topic in _topics(wiki) if page_key(topic.page) == key), None)
    replaces = {page_key(name) for name in topic.replaces} - {key} if topic else set()
    pages = list(_wiki_pages(wiki))
    matches = [path for path in pages if page_key(path.stem) == key]
    target = None
    if len(matches) == 1:
        target = matches[0]
    elif not matches:
        target = _wiki_target(f"{page}.md", wiki)
    impacted = []
    for path in pages:
        if path == target:
            continue
        if page_key(path.stem) in replaces:
            impacted.append(path.relative_to(wiki).as_posix())
        elif replaces:
            text = _text(path, wiki)
            if _relink(text, replaces, page) != text:
                impacted.append(path.relative_to(wiki).as_posix())
    return target, impacted


def _find(root: Path, wiki: Path, item_id: str) -> _Review:
    if item_id.startswith("compile:"):
        rows = _compile_rows(root, wiki)
    elif item_id.startswith("correction:"):
        rows = _correction_rows(root, wiki)
    else:
        rows = _patch_rows(root, wiki)
    for row in rows:
        if row.id == item_id:
            return row
    raise KeyError("unknown wiki review item")


def reviews(root: Path, wiki: Path) -> list[dict]:
    """Summaries contain the review ID, title and status only."""
    wiki = wiki.absolute()
    rows = [*_patch_rows(root, wiki), *_compile_rows(root, wiki), *_correction_rows(root, wiki)]
    rows.sort(key=lambda row: (row.status in {"applied", "resolved"}, row.title.casefold(), row.id))
    return [{"id": row.id, "title": mask(row.title), "status": mask(row.status)} for row in rows]


def _refs(row: _Review, root: Path) -> list[str]:
    if row.operation:
        refs = row.operation.evidence
    elif row.correction:
        refs = _strings(row.correction.get("old_refs")) + _strings(row.correction.get("new_refs"))
    else:
        draft = row.compile_record.get("draft", {})
        issue = row.compile_record.get("issue", {})
        event = row.compile_record.get("event", {})
        refs = _strings(draft.get("sources")) + _strings(event.get("evidence_refs"))
        for claim in _objects(draft.get("claim_sources")):
            for source in _objects(claim.get("sources")):
                refs.extend(_strings(source.get("refs")))
        removed = [*_objects(draft.get("removed")), *_objects(issue.get("removed"))]
        if removed:
            wanted = {
                (source.get("session"), source.get("note"))
                for claim in removed
                for source in _objects(claim.get("sources"))
                if isinstance(source.get("session"), str) and isinstance(source.get("note"), int)
            }
            notes = _json_object(root / "data/wiki_compile/evidence" / f"{page_id(row.title)}.json", root)
            for note in _objects(notes.get("notes")):
                if isinstance(note.get("session"), str) and isinstance(note.get("number"), int):
                    if (note["session"], note["number"]) in wanted:
                        refs.extend(_strings(note.get("refs")))
    return list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and _REF.fullmatch(ref)))


def review(root: Path, wiki: Path, item_id: str) -> dict:
    """Compare the latest page with the stored proposal without opening raw sources."""
    wiki = wiki.absolute()
    row = _find(root, wiki, item_id)
    if row.compile_record:
        target, impacted = _compile_targets(wiki, row.title)
    else:
        target, impacted = _wiki_target(row.target, wiki), []
    file = target.relative_to(wiki).as_posix() if target else ""
    current = _text(target, wiki) if target else ""
    body = row.compile_record.get("draft", {}).get("body")
    before, after = current, current
    if row.operation:
        before = row.operation.diff.get("before", "")
        after = row.operation.diff.get("after", "")
    elif row.correction:
        before = str(row.correction.get("old_text") or "")
        after = str(row.correction.get("new_text") or "")
        impacted = [f"{file}#{section}" for section in _strings(row.correction.get("sections"))]
    elif isinstance(body, str):
        after = f"# {row.title}\n\n{body}"
    diff = "\n".join(
        unified_diff(
            before.splitlines(),
            after.splitlines(),
            "before",
            "proposed",
            lineterm="",
        )
    )
    return {
        "current": mask(current),
        "diff": mask(diff),
        "impact": [mask(path) for path in dict.fromkeys([file, *impacted]) if path],
        "sources": [mask(ref) for ref in _refs(row, root)],
        "file": file if target and target.is_file() else None,
    }


def _raw_bundle(root: Path, scope: str, session: str) -> dict[str, Any]:
    directories = _EXPORT_DIRS.values() if scope == "session" else [_EXPORT_DIRS[scope]]
    exports = root / "data/exports"
    candidates = [exports / directory / f"{session}.json" for directory in directories]
    paths: list[Path] = []
    for path in candidates:
        try:
            check(path, root)
            archive = check(archive_path_for(path), root)
            if path.is_file() or archive.is_file():
                paths.append(path)
        except (OSError, ValueError):
            continue
    if len(paths) > 1:
        ledger = _json_object(root / "data/index/session_ledger.json", root)
        record = _object(_object(ledger.get("session_finalize")).get(session))
        selected = _object(record.get("artifact_paths")).get("raw_export_path")
        paths = [path for path in paths if str(path.absolute()) == selected]
    if len(paths) != 1:
        return {}
    try:
        bundle = _object(json.loads(read_artifact_text(paths[0])))
    except (*ARCHIVE_READ_ERRORS, ValueError):
        return {}
    return bundle if _object(bundle.get("session")).get("id") == session else {}


def review_evidence(root: Path, wiki: Path, item_id: str) -> str:
    """Open only the cited message IDs in the configured project's masked exports."""
    row = _find(root, wiki.absolute(), item_id)
    sources: list[str] = []
    seen: set[tuple[str, int, str]] = set()
    bundles: dict[tuple[str, str], dict[str, Any]] = {}
    for ref in _refs(row, root):
        match = _MESSAGE_REF.fullmatch(ref)
        if not match:
            continue
        scope, session, ids = match.groups()
        key = (scope, session)
        if key not in bundles:
            bundles[key] = _raw_bundle(root, scope, session)
        wanted = {int(value) for value in ids.split(",")}
        for message in _objects(bundles[key].get("messages")):
            mid, content = message.get("id"), message.get("content")
            if type(mid) is not int or mid not in wanted or not isinstance(content, str) or not content.strip():
                continue
            entry = (session, mid, content)
            if entry not in seen:
                seen.add(entry)
                sources.append(f"{ref} · message {mid} · {message.get('role', '')}\n{content}")
    return mask("\n\n".join(sources))
