from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from agent_context_substrate.atom_lifecycle import propose_atom_revision, review_atom_revision
from agent_context_substrate.models import ContextPacket, RawSessionReference
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.retrieval import expand_hit
from agent_context_substrate.retrieval_graph import GraphFilter, ensure_current_topic_map_hit, search_topic_map
from agent_context_substrate.retrieval_ids import decode_hit_id, encode_hit_id
from agent_context_substrate.topic_map import build_topic_map, export_topic_map


def _export_graph(root, wiki):
    path, _ = export_topic_map(topic_map=build_topic_map(project_root=root, wiki_root=wiki), project_root=root)
    return path


def _node_hit(root, wiki, terms, node_id):
    return next(
        decode_hit_id(hit.hit_id)
        for hit in search_topic_map(terms, root, wiki_root=wiki)
        if decode_hit_id(hit.hit_id).get("node_id") == node_id
    )


def _write_packet(root, title, session):
    path = root / "data/exports/context_packets/demo.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    packet = ContextPacket("demo", title, "", raw_pointers=[RawSessionReference(session, [1], "codex", None, None, None)])
    path.write_text(json.dumps(packet.to_dict()), encoding="utf-8")


@pytest.mark.parametrize("source", ["wiki", "packet"])
def test_graph_open_rebuilds_a_saved_title_after_reexport(tmp_path, source):
    root = tmp_path / "project"
    wiki = tmp_path / "wiki"
    wiki.mkdir()

    def write_title(title):
        if source == "wiki":
            (wiki / "guide.md").write_text(f"# {title}\n", encoding="utf-8")
        else:
            _write_packet(root, title, "session")

    node_id = "wiki_page:guide.md" if source == "wiki" else "packet:demo"
    write_title("Retired indigo heading")
    graph = _export_graph(root, wiki)
    saved = _node_hit(root, wiki, ["indigo"], node_id)
    assert saved["title"] == "Retired indigo heading"
    write_title("Current amber heading")
    assert _export_graph(root, wiki) == graph

    for include_history in (False, True):
        updated, record = ensure_current_topic_map_hit(graph, root, wiki, saved, include_history=include_history)
        assert updated["title"] == record["label"] == "Current amber heading"
        assert updated["node_type"] == record["type"]
        assert "indigo" not in json.dumps((updated, record))
        detail = expand_hit(encode_hit_id(saved), project_root=root, wiki_root=wiki, include_history=include_history)
        assert detail.hit.title == "Current amber heading"
        assert detail.metadata["node_type"] == record["type"]
        assert json.loads(detail.content) == record
        assert "indigo" not in json.dumps(decode_hit_id(detail.hit.hit_id))


def test_graph_open_rebuilds_connected_reverse_path_and_rejects_disconnected_path(tmp_path):
    root = tmp_path / "project"
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "a.md").write_text("# Amber entry\n[[b]]\n", encoding="utf-8")
    (wiki / "b.md").write_text("# Indigo entry\n[[c]]\n", encoding="utf-8")
    (wiki / "c.md").write_text("# Ochre entry\n", encoding="utf-8")
    graph = _export_graph(root, wiki)
    saved = next(
        entry for hit in search_topic_map(
            ["links_to"], root, wiki_root=wiki, graph_depth=1, graph_filter=GraphFilter(direction="in"),
        )
        if (entry := decode_hit_id(hit.hit_id)).get("path_nodes") == ["wiki_page:b.md", "wiki_page:a.md"]
    )
    saved.update(title="Retired title", path_summary="Retired summary", provenance=["Retired provenance"])
    updated, record = ensure_current_topic_map_hit(graph, root, wiki, saved)
    assert record["path_nodes"] == ["wiki_page:b.md", "wiki_page:a.md"]
    assert record["path_edges"] == [{"source": "wiki_page:a.md", "target": "wiki_page:b.md", "type": "links_to"}]
    assert "Retired" not in json.dumps((updated, record))
    detail = expand_hit(encode_hit_id(saved), project_root=root, wiki_root=wiki)
    assert json.loads(detail.content) == record
    assert decode_hit_id(detail.hit.hit_id) == updated
    with pytest.raises(ValueError, match="Invalid topic map path"):
        ensure_current_topic_map_hit(graph, root, wiki, {**saved, "path_nodes": ["wiki_page:c.md", "wiki_page:a.md"]})


def test_approved_withdrawal_hides_unlinked_wiki_and_packet_nodes(tmp_path, monkeypatch):
    root = tmp_path / "project"
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    title = "Withdraw the indigo service address"
    (wiki / "guide.md").write_text(f"# {title}\n", encoding="utf-8")
    (wiki / "unrelated.md").write_text("# Unrelated indigo service notes\n", encoding="utf-8")
    _write_packet(root, title, "source-session")
    paths = HarnessPaths(project_root=root, wiki_root=wiki)
    claims = paths.data_dir / "atoms" / "claims.jsonl"
    claims.parent.mkdir(parents=True)
    claims.write_text(json.dumps({
        "atom_id": "source-claim", "text": title, "session_id": "source-session", "evidence_message_ids": [1],
    }) + "\n", encoding="utf-8")
    graph = _export_graph(root, wiki)
    saved = [_node_hit(root, wiki, ["indigo"], key) for key in ("wiki_page:guide.md", "packet:demo")]

    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    event, created = propose_atom_revision(
        paths=paths, kind="retract", target="source-claim", reason="Confirmed in review",
        evidence_refs=["codex-thread:review#messages=2"], event_time=when.isoformat(), now=when,
    )
    assert created
    assert review_atom_revision(paths=paths, event_id=event.event_id, decision="approved") == "approved"
    for old in saved:
        with pytest.raises(ValueError, match="withdrawn"):
            ensure_current_topic_map_hit(graph, root, wiki, old)
        historical, _ = ensure_current_topic_map_hit(graph, root, wiki, old, include_history=True)
        assert historical["title"] == title
    assert _node_hit(root, wiki, ["indigo"], "wiki_page:unrelated.md")["title"] == "Unrelated indigo service notes"

    def visible_aggregates():
        return {
            node_id for hit in search_topic_map(["indigo"], root, wiki_root=wiki)
            if (node_id := decode_hit_id(hit.hit_id).get("node_id", "")).startswith(("packet:", "wiki_page:"))
        }

    assert visible_aggregates() == {"wiki_page:unrelated.md"}

    (wiki / "guide.md").write_text("# Reviewed amber heading\n", encoding="utf-8")
    # A newly safe source does not make an old graph label current.
    assert visible_aggregates() == {"wiki_page:unrelated.md"}
    _export_graph(root, wiki)
    current, _ = ensure_current_topic_map_hit(graph, root, wiki, saved[0])
    assert current["title"] == "Reviewed amber heading"

    open_page = Path.open

    def unreadable_guide(path, *args, **kwargs):
        if path == wiki / "guide.md":
            raise PermissionError("synthetic unreadable wiki page")
        return open_page(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable_guide)
    assert not search_topic_map(["amber"], root, wiki_root=wiki)
    assert visible_aggregates() == {"wiki_page:unrelated.md"}


def test_graph_validation_does_not_read_a_new_wiki_alias(tmp_path, monkeypatch):
    root = tmp_path / "project"
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = wiki / "guide.md"
    page.write_text("# Cobalt heading\n", encoding="utf-8")
    _export_graph(root, wiki)
    replacement = wiki / "replacement.md"
    replacement.write_text("# Cobalt heading\n", encoding="utf-8")
    page.unlink()
    try:
        page.symlink_to(replacement)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    ledger = root / "data/atoms/lifecycle.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.touch()
    open_page = Path.open

    def reject_alias_read(path, *args, **kwargs):
        assert path not in {page, replacement}
        return open_page(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", reject_alias_read)
    assert not search_topic_map(["cobalt"], root, wiki_root=wiki, reviewed=({}, {"claim:retired"}))
