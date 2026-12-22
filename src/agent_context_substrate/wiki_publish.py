"""Put a checked draft of ``wiki_compile`` into the wiki.

The compiled page takes over the pages it replaces: they move to a backup folder, and
links to them point to the new page. From then on sentence-level updates skip it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import re

from .paths import HarnessPaths
from .process_lock import InterProcessFileLock, shared_wiki_writer_lock_path
from .wiki_compile import MAX_DROPPED_SHARE, Draft
from .wiki_config import UNCLASSIFIED_REVIEW_SECTION
from .wiki_evidence import page_id, write_json
from .wiki_page_body import page_summary
from .wiki_pages import collect_durable_wiki_pages, frontmatter_fields
from .wiki_registration import append_log_entry
from .wiki_topics import WikiTopic, load_topics, page_key, topic_page_for, validate_topic_ownership


COMPILED_STATUS = "compiled"
_LINK = re.compile(r"\[\[([^\]|#\\]+)([^\]]*)\]\]")
_FOOTNOTE = re.compile(r"\[\^\d+\]")
_INDEX_ENTRY = re.compile(r"^- \[\[([^\]|#]+)[^\]]*\]\]")


class PublishRefused(RuntimeError):
    """Publishing would lose something or put an unreliable page in the wiki."""


@dataclass
class PublishPlan:
    target: Path
    writes: dict[Path, str] = field(default_factory=dict)
    removes: list[Path] = field(default_factory=list)

    @property
    def relinked(self) -> list[Path]:
        return [path for path in self.writes if path != self.target and path.name != "index.md"]


def compile_dir_for(project_root: Path | str) -> Path:
    return Path(project_root) / "data" / "wiki_compile"


def compiled_page_covering(wiki_root: Path | str, name: str) -> str | None:
    """The published compiled page that owns ``name``; sentence-level updates must leave it alone."""

    try:
        page = topic_page_for(name, load_topics(wiki_root))
    except (OSError, ValueError):
        return None  # a broken topics file must not stop session finalize
    if page is None:
        return None
    return page if any(_is_compiled(path) for path in _pages_named(Path(wiki_root), {page_key(page)})) else None


def plan_publish(paths: HarnessPaths, topic: WikiTopic, draft: Draft, *, overwrite_edits: bool = False) -> PublishPlan:
    wiki_root = Path(paths.wiki_root)
    from .wiki_review import draft_correction_conflicts

    conflicts = draft_correction_conflicts(paths, draft)
    if conflicts:
        raise PublishRefused("stale evidence: approved corrections require rebuilding: " + ", ".join(conflicts))
    try:
        validate_topic_ownership(wiki_root, topic)
    except ValueError as exc:
        raise PublishRefused(str(exc)) from exc
    if any(item.get("verdict") == "conflict" for item in draft.removed):
        raise PublishRefused("conflicting evidence: review both sources before publishing")
    if draft.dropped_share > MAX_DROPPED_SHARE:
        raise PublishRefused(
            f"{draft.counts.get('removed', 0)} of {draft.counts.get('claims', 0)} claims failed the check; build again"
        )
    own_key = page_key(topic.page)
    own = _pages_named(wiki_root, {own_key})
    if len(own) > 1:
        raise PublishRefused(f"several wiki pages are called {topic.page!r}: {', '.join(map(str, own))}")
    target = own[0] if own else wiki_root / f"{topic.page}.md"
    if own and _is_compiled(target):
        if not overwrite_edits and _digest(_read(target)) != _published(paths).get(page_id(topic.page)):
            raise PublishRefused(
                f"{target.name} was edited after it was published; add --overwrite-edits to replace it (a backup is kept)"
            )
    elif own and own_key not in {page_key(name) for name in topic.replaces}:
        raise PublishRefused(f"{target.name} was not compiled; list it under \"replaces\" to replace it")
    replaced = _pages_named(wiki_root, {page_key(name) for name in topic.replaces} - {own_key})
    old_keys = {page_key(path.stem) for path in replaced} | {page_key(name) for name in topic.replaces}
    created = frontmatter_fields(target).get("created", "") if own else ""
    text = _page_text(topic, draft, created=created)
    plan = PublishPlan(target=target, writes={target: text}, removes=replaced)
    for path in collect_durable_wiki_pages(wiki_root):
        if path == target or path in replaced:
            continue
        before = _read(path)
        after = _relink(before, old_keys, target.stem)
        if after != before:
            plan.writes[path] = after
    index = wiki_root / "index.md"
    plan.writes[index] = _index_text(
        _read(index) if index.is_file() else "# Wiki Index\n", old_keys | {own_key}, target.stem, page_summary(_FOOTNOTE.sub("", text))
    )
    return plan


def publish(
    paths: HarnessPaths, topic: WikiTopic, draft: Draft, *, overwrite_edits: bool = False, now: datetime | None = None
) -> tuple[PublishPlan, Path | None]:
    """Write under the wiki writer locks; a failed write puts every touched file back.

    The backup folder is None when the wiki already holds this draft.
    """

    wiki_root = Path(paths.wiki_root)
    moment = now or datetime.now(timezone.utc)
    with InterProcessFileLock(paths.index_dir / "wiki_writer.lock", timeout_seconds=30.0):
        with InterProcessFileLock(shared_wiki_writer_lock_path(wiki_root), timeout_seconds=30.0):
            recover_compile_publications(paths)
            plan = plan_publish(paths, topic, draft, overwrite_edits=overwrite_edits)
            if not plan.removes and all(path.is_file() and _read(path) == text for path, text in plan.writes.items()):
                return plan, None
            log = wiki_root / "log.md"
            backup = paths.data_dir / "wiki_patches" / "compile-backups" / moment.strftime("%Y%m%dT%H%M%S%fZ")
            published_path = _published_path(paths)
            lineage_path = compile_dir_for(paths.project_root) / "published-sources" / f"{page_id(topic.page)}.json"
            touched = {path: path.read_bytes() if path.is_file() else None
                       for path in [*plan.writes, *plan.removes, log, published_path, lineage_path]}
            snapshots: dict[Path, Path] = {}
            for path, content in touched.items():
                if content is not None:
                    try:
                        relative = path.relative_to(wiki_root)
                    except ValueError:
                        relative = Path("_acs_state") / path.relative_to(paths.project_root)
                    saved = backup / relative
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    saved.write_bytes(content)
                    snapshots[path] = saved
            published = _published(paths)
            for path in plan.relinked:
                key = page_id(path.stem)
                before = (touched[path] or b"").decode("utf-8").replace("\r\n", "\n")
                if published.get(key) == _digest(before):
                    published[key] = _digest(plan.writes[path])
            published[page_id(topic.page)] = _digest(plan.writes[plan.target])
            lineage = {"page": topic.page, "published_at": moment.isoformat(),
                       "revision_events": draft.revision_events, "claim_sources": draft.claim_sources}
            expected = {path: text.replace("\n", "\r\n" if b"\r\n" in (touched[path] or b"") else "\n").encode("utf-8")
                        for path, text in plan.writes.items()}
            expected.update({path: None for path in plan.removes})
            expected[published_path] = json.dumps(published, ensure_ascii=False, indent=1).encode("utf-8")
            expected[lineage_path] = json.dumps(lineage, ensure_ascii=False, indent=1).encode("utf-8")
            log_before = _read(log) if log.is_file() else "# Wiki Log\n"
            if log_before and not log_before.endswith("\n"):
                log_before += "\n"
            log_entry = "\n".join([f"## [{moment.date().isoformat()}] wiki-compile | {topic.page}", *_log_lines(plan, draft)]) + "\n"
            expected[log] = (log_before + ("\n" if log_before.strip() else "") + log_entry).replace("\n", os.linesep).encode("utf-8")
            manifest_path = backup / "transaction.json"
            manifest = {"status": "prepared", "entries": [
                {"path": str(path.resolve()), "backup": str(snapshots[path].resolve()) if path in snapshots else None,
                 "before": _bytes_digest(content), "after": _bytes_digest(expected[path])}
                for path, content in touched.items()]}
            write_json(manifest_path, manifest)
            try:
                for path, text in plan.writes.items():
                    newline = "\r\n" if b"\r\n" in (touched[path] or b"") else "\n"
                    _write_atomic(path, text.replace("\n", newline).encode("utf-8"))
                for path in plan.removes:
                    path.unlink()
                append_log_entry(log, f"## [{moment.date().isoformat()}] wiki-compile | {topic.page}", _log_lines(plan, draft))
                write_json(published_path, published)
                write_json(lineage_path, lineage)
                write_json(manifest_path, {**manifest, "status": "completed"})
            except Exception:
                for path, content in touched.items():
                    if content is None:
                        path.unlink(missing_ok=True)
                    else:
                        _write_atomic(path, content)
                write_json(manifest_path, {**manifest, "status": "rolled_back"})
                raise
    return plan, backup


def _page_text(topic: WikiTopic, draft: Draft, *, created: str) -> str:
    day = draft.built_at[:10]
    frontmatter = [
        "---",
        f"title: {json.dumps(topic.page, ensure_ascii=False)}",
        f"lang: {draft.language}",
        "type: knowledge",
        f"status: {COMPILED_STATUS}",
        f"created: {created or day}",
        f"updated: {day}",
        f"sources: {json.dumps(draft.sources, ensure_ascii=False)}",
    ]
    aliases = [name for name in topic.replaces if page_key(name) != page_key(topic.page)]
    if aliases:
        frontmatter.append(f"aliases: {json.dumps(aliases, ensure_ascii=False)}")
    return "\n".join([*frontmatter, "---", f"# {topic.page}", "", draft.body.strip(), ""])


def _relink(text: str, old_keys: set[str], stem: str) -> str:
    def replace(match: re.Match[str]) -> str:
        if page_key(match.group(1)) not in old_keys or match.group(1) == stem:
            return match.group(0)
        # A heading anchor of the old page does not exist in the new one.
        alias = re.search(r"\\?\|.*", match.group(2))
        return f"[[{stem}{alias.group(0) if alias else ''}]]"

    return _LINK.sub(replace, text)


def _index_text(text: str, keys: set[str], stem: str, summary: str) -> str:
    """One entry for the page, in the place of the first page it covers."""

    entry = f"- [[{stem}]] — {summary}"
    lines: list[str] = []
    placed = False
    for line in text.splitlines():
        match = _INDEX_ENTRY.match(line)
        if match and page_key(match.group(1)) in keys:
            if not placed:
                lines.append(entry)
                placed = True
            continue
        lines.append(line)
    if not placed:
        heading = f"## {UNCLASSIFIED_REVIEW_SECTION}"
        if heading not in lines:
            lines += ["", heading]
        end = lines.index(heading) + 1
        while end < len(lines) and lines[end].startswith("- "):
            end += 1
        lines.insert(end, entry)
    return "\n".join(lines) + "\n"


def _log_lines(plan: PublishPlan, draft: Draft) -> list[str]:
    lines = [f"- Created/updated: `{plan.target.name}`", f"- Source sessions: {len(draft.sources)}"]
    if plan.removes:
        lines.append("- Replaced: " + ", ".join(f"`{path.name}`" for path in plan.removes))
    return lines


def _pages_named(wiki_root: Path, keys: set[str]) -> list[Path]:
    return [path for path in collect_durable_wiki_pages(wiki_root) if page_key(path.stem) in keys]


def _is_compiled(path: Path) -> bool:
    return frontmatter_fields(path).get("status") == COMPILED_STATUS


def _published_path(paths: HarnessPaths) -> Path:
    return compile_dir_for(paths.project_root) / "published.json"


def _published(paths: HarnessPaths) -> dict[str, str]:
    path = _published_path(paths)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.compile.tmp")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _bytes_digest(content: bytes | None) -> str | None:
    return hashlib.sha256(content).hexdigest() if content is not None else None


def recover_compile_publications(paths: HarnessPaths) -> int:
    """Rollback interrupted publishes; refuse recovery over later human changes.

    The caller must hold both wiki writer locks, as ``publish`` does.
    """
    recovered = 0
    directory = paths.data_dir / "wiki_patches" / "compile-backups"
    for manifest_path in sorted(directory.glob("*/transaction.json")):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("status") != "prepared":
            continue
        restores: dict[Path, bytes | None] = {}
        for entry in manifest["entries"]:
            target = Path(entry["path"]).resolve()
            compile_root = compile_dir_for(paths.project_root).resolve()
            valid_page = target.is_relative_to(Path(paths.wiki_root).resolve()) and target.suffix == ".md"
            valid_meta = target == _published_path(paths).resolve() or (
                target.parent == compile_root / "published-sources" and re.fullmatch(r"[a-f0-9]{16}\.json",target.name)
            )
            if not (valid_page or valid_meta):
                raise PublishRefused("unsafe publication recovery path")
            current = target.read_bytes() if target.is_file() else None
            if _bytes_digest(current) not in {entry["before"], entry["after"]}:
                raise PublishRefused(f"recovery conflict: {target.name} changed after interrupted publication")
            content = None
            if entry["backup"]:
                snapshot = Path(entry["backup"]).resolve()
                if not snapshot.is_relative_to(manifest_path.parent.resolve()):
                    raise PublishRefused("unsafe publication snapshot path")
                content = snapshot.read_bytes()
                if _bytes_digest(content) != entry["before"]:
                    raise PublishRefused("publication recovery snapshot checksum differs")
            restores[target] = content
        for target, content in restores.items():
            if content is None:
                target.unlink(missing_ok=True)
            else:
                _write_atomic(target, content)
        write_json(manifest_path, {**manifest, "status": "recovered"})
        recovered += 1
    return recovered
