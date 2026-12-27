"""Model a same-stamp edit without relying on platform-specific ctime semantics."""

import os
from pathlib import Path

import pytest

from agent_context_substrate import conversation_index, retrieval_packets, wiki_evidence


def rewrite_with_same_stamp(monkeypatch: pytest.MonkeyPatch, path: Path, contents: str) -> None:
    read_stamp = wiki_evidence.export_stamp
    before, info = read_stamp(path), path.stat()
    assert before and contents != path.read_text(encoding="utf-8")
    path.write_text(contents, encoding="utf-8")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    after = read_stamp(path)
    assert after and after.rsplit(":", 1)[0] == before.rsplit(":", 1)[0]
    if after != before:
        # POSIX updates ctime on write and utime. Simulate a filesystem
        # that cannot distinguish just these two versions. Other paths,
        # size changes and further replacements retain their real stamps.
        def visible_stamp(value):
            current = read_stamp(value)
            return before if current == after and Path(value) == path else current

        for module in (wiki_evidence, conversation_index, retrieval_packets):
            monkeypatch.setattr(module, "export_stamp", visible_stamp)
    assert wiki_evidence.export_stamp(path) == before
