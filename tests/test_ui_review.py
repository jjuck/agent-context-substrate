from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.promotions import PromotionCandidate
from agent_context_substrate.ui_review import review, review_evidence, reviews
from agent_context_substrate.wiki_evidence import page_id
from agent_context_substrate.wiki_patches import plan_wiki_patch_proposal
from agent_context_substrate.wiki_review import compile_review_items


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _json(path: Path, value) -> None:
    _write(path, json.dumps(value, ensure_ascii=False))


def _patch(root: Path, wiki: Path):
    candidate = PromotionCandidate(
        candidate_id="thread-a-candidate-1",
        packet_id="thread-a",
        kind="wiki_update",
        target_page="개발 절차",
        reason="A confirmed workflow",
        evidence=["claim:a", "codex-thread:thread-a#messages=12"],
        proposed_change="Run the checks after switching versions.",
        proposed_action="update_existing",
        confidence=0.9,
        status="pending",
    )
    proposal = plan_wiki_patch_proposal(packet_id="thread-a", candidates=[candidate], wiki_root=wiki)
    _json(root / "data/wiki_patches/thread-a.json", proposal.to_dict())
    return proposal.operations[0]


def test_proposal_is_read_only_and_raw_is_only_opened_by_id(tmp_path, monkeypatch):
    root, wiki = tmp_path / "project", tmp_path / "wiki"
    wiki.mkdir()
    op = _patch(root, wiki)
    page = wiki / op.target
    _write(page, "# Current page\n\npassword = private-page-token\n")
    raw = root / "data/exports/raw/codex/thread-a.json.gz"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(
        gzip.compress(
            json.dumps(
                {
                    "session": {"id": "thread-a", "source": "codex"},
                    "messages": [
                        {"id": 12, "role": "user", "content": "Use the stable option. password = private-source-token"},
                        {"id": 13, "role": "user", "content": "Uncited original text"},
                    ],
                }
            ).encode()
        )
    )
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    from agent_context_substrate import ui_review

    with monkeypatch.context() as ctx:

        def unexpected(*_args):
            pytest.fail("raw exports must only be opened by the explicit evidence query")

        ctx.setattr(ui_review, "read_artifact_text", unexpected)
        assert reviews(root, wiki) == [{"id": op.patch_id, "title": op.target, "status": "proposed"}]
        result = review(root, wiki, op.patch_id)
        assert "# Current page" in result["current"]
        assert "private-page-token" not in result["current"]
        assert "+" in result["diff"] and "Run the checks" in result["diff"]
        assert result["file"] == op.target
        assert result["impact"] == [op.target]
        assert result["sources"] == ["claim:a", "codex-thread:thread-a#messages=12"]

    source = review_evidence(root, wiki, op.patch_id)
    assert "Use the stable option" in source
    assert "REDACTED_SECRET" in source
    assert "private-source-token" not in source and "Uncited original text" not in source
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


def test_unsafe_wiki_target_is_skipped(tmp_path):
    root, wiki = tmp_path / "project", tmp_path / "wiki"
    wiki.mkdir()
    op = _patch(root, wiki)
    record = root / "data/wiki_patches/thread-a.json"
    payload = json.loads(record.read_text(encoding="utf-8"))
    payload["operations"].append({**op.to_dict(), "patch_id": "unsafe", "target": "../outside.md"})
    _json(record, payload)
    with pytest.raises(KeyError):
        review(root, wiki, "unsafe")


def test_raw_archive_link_is_skipped(tmp_path):
    root, wiki = tmp_path / "project", tmp_path / "wiki"
    wiki.mkdir()
    op = _patch(root, wiki)
    outside = tmp_path / "outside.json.gz"
    outside.write_bytes(
        gzip.compress(b'{"session":{"id":"thread-a"},"messages":[{"id":12,"content":"private outside text"}]}')
    )
    link = root / "data/exports/raw/codex/thread-a.json.gz"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    assert review_evidence(root, wiki, op.patch_id) == ""


def test_compile_review_does_not_return_internal_evidence_quotes(tmp_path):
    root, wiki = tmp_path / "project", tmp_path / "wiki"
    page = "Render pipeline"
    _write(wiki / f"guides/{page}.md", "# Published renderer\n")
    _write(wiki / "Old Renderer.md", "# Older renderer\n")
    _write(wiki / "Related.md", "# Related\n\nSee [[Old Renderer|notes]].\n")
    _json(
        wiki / "_system/topics.json",
        [
            {"page": page, "terms": ["renderer"], "scope": "Renderer design", "replaces": ["Old Renderer"]},
        ],
    )
    identifier = page_id(page)
    _json(
        root / f"data/wiki_compile/drafts/{identifier}.json",
        {
            "page": page,
            "body": "Curated summary.",
            "sources": ["packet:s1"],
            "removed": [{"verdict": "conflict", "sources": [{"note": 1, "session": "s1", "quote": "private quote"}]}],
        },
    )
    _json(
        root / f"data/wiki_compile/evidence/{identifier}.json",
        {
            "page": page,
            "notes": [{"number": 1, "session": "s1", "refs": ["session:s1#message=4"]}],
        },
    )
    paths = HarnessPaths(project_root=root, wiki_root=wiki)
    status = compile_review_items(paths)[0]["status"]
    assert reviews(root, wiki) == [{"id": f"compile:{identifier}", "title": page, "status": status}]
    result = review(root, wiki, f"compile:{identifier}")
    assert result["file"] == f"guides/{page}.md"
    assert result["impact"] == [f"guides/{page}.md", "Old Renderer.md", "Related.md"]
    assert "+Curated summary." in result["diff"]
    assert result["sources"] == ["packet:s1", "session:s1#message=4"]
    assert "private quote" not in json.dumps(result)


def test_approved_correction_review_reuses_cli_impact(tmp_path):
    root, wiki = tmp_path / "project", tmp_path / "wiki"
    paths = HarnessPaths(project_root=root, wiki_root=wiki)
    _write(wiki / "settings.md", "# Settings\n\n## Storage\n\nDefault to temporary storage.\n")
    _write(
        root / "data/atoms/claims.jsonl",
        json.dumps(
            {
                "text": "Default to temporary storage.",
                "atom_id": "claim-1",
                "session_id": "original",
                "evidence_message_ids": [2],
            }
        ),
    )
    event, _ = propose_atom_revision(
        paths=paths,
        kind="revise",
        target="claim-1",
        new_text="Default to durable storage.",
        evidence_refs=["session:updated#message=3"],
        reason="Operator corrected the default",
        event_time="2026-12-02T09:00:00+00:00",
    )
    assert reviews(root, wiki) == []
    assert review_atom_revision(paths=paths, event_id=event.event_id, decision="approved") == "approved"
    items = reviews(root, wiki)
    assert [item["status"] for item in items] == [compile_review_items(paths)[0]["status"]]
    result = review(root, wiki, items[0]["id"])
    assert "-Default to temporary storage." in result["diff"]
    assert "+Default to durable storage." in result["diff"]
    assert result["impact"] == ["settings.md", "settings.md#Storage"]
    assert "session:original#message=2" in result["sources"]
    assert "session:updated#message=3" in result["sources"]
