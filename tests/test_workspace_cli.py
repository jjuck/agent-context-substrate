import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_context_substrate import cli, query_expansion
from agent_context_substrate.commands import codex, recall


@pytest.fixture
def installed_paths(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("scoped calls must not resolve the wiki or expand the query")

    monkeypatch.setattr(cli, "resolve_wiki_root", unexpected)
    monkeypatch.setattr(query_expansion, "expander_from_args", unexpected)
    monkeypatch.setattr(recall, "search_knowledge", unexpected)
    return ["--project-root", str(tmp_path)]


@pytest.mark.parametrize("workspace", ["D:/Foreign/Workspace", "/usr/local/Workspace"])
def test_scoped_search_forwards_original_absolute_directory(installed_paths, workspace, monkeypatch, capsys):
    calls = []

    def search(query, **options):
        calls.append((query, options))
        return []

    monkeypatch.setattr(codex, "search_knowledge", search)
    assert cli.main([
        "search-knowledge", "--query", "version", "--workspace", workspace,
        "--mode", "conversation", "--include-history", "--limit", "7", "--per-session", "3",
        "--backend", "lexical", "--json", *installed_paths,
    ]) == 0
    assert len(calls) == 1
    query, options = calls[0]
    assert query == "version"
    assert options["workspace"] == workspace
    assert options["include_history"]
    assert (options["limit"], options["per_session"], options["backend"]) == (7, 3, "lexical")
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("flags", [
    ["--include-raw"], ["--memory-project", "project"], ["--rollout-project", "project"],
    ["--mode", "graph"], ["--mode", "recovery"], ["--expand", "auto"],
    ["--expansions-file", "unused.json"], ["--per-session", "2"],
])
def test_scoped_search_rejects_unsupported_combinations_before_search(installed_paths, flags, monkeypatch):
    monkeypatch.setattr(codex, "search_knowledge", lambda *a, **kw: pytest.fail("search called"))
    with pytest.raises(SystemExit, match="--workspace|--per-session"):
        cli.main(["search-knowledge", "--query", "version", "--workspace", "/test/Workspace", *flags, *installed_paths])


def test_scoped_recall_skips_wiki_and_repeats_scope_in_open_example(installed_paths, monkeypatch, capsys):
    workspace = "/foreign/Workspace"
    hit = SimpleNamespace(title="Recorded", snippet="Result", provenance=["conversation:session#passage=1"])

    def search(query, **options):
        assert query == "version"
        assert (options["workspace"], options["per_session"], options["limit"]) == (workspace, 1, 4)
        assert options["include_history"]
        return [hit]

    def open_passage(ref, **options):
        assert ref == "session#1"
        assert options["workspace"] == workspace
        assert options["include_history"]
        return "passage"

    monkeypatch.setattr(recall, "search_conversations", search)
    monkeypatch.setattr(recall, "open_passage", open_passage)
    args = ["recall", "--workspace", workspace, "--include-history", *installed_paths]
    assert cli.main([*args, "version", "--limit", "4", "--per-session", "1"]) == 0
    output = capsys.readouterr().out
    assert 'recall --workspace "DIR" --include-history --open REF' in output
    assert workspace not in output
    assert cli.main([*args, "--open", "session#1"]) == 0
    assert capsys.readouterr().out == "passage\n"


def test_scoped_expand_forwards_workspace_and_history(installed_paths, monkeypatch, capsys):
    def expand(hit_id, **options):
        assert hit_id == "synthetic-hit"
        assert options["workspace"] == "D:/Foreign/Workspace"
        assert options["include_history"]
        return SimpleNamespace(content="detail")

    monkeypatch.setattr(codex, "expand_hit", expand)
    args = ["expand-hit", "--hit-id", "synthetic-hit", "--workspace", "D:/Foreign/Workspace", *installed_paths]
    assert cli.main([*args, "--include-history"]) == 0
    assert capsys.readouterr().out == "detail\n"
    with pytest.raises(SystemExit, match="--memory-project"):
        cli.main([*args, "--memory-project", "synthetic"])


@pytest.mark.parametrize("error", [ValueError, OSError, sqlite3.OperationalError])
def test_scoped_failures_do_not_include_paths(installed_paths, monkeypatch, capsys, error):
    secret = "/foreign/do-not-print"

    def fail(*args, **kwargs):
        raise error(secret)

    monkeypatch.setattr(codex, "search_knowledge", fail)
    monkeypatch.setattr(codex, "expand_hit", fail)
    monkeypatch.setattr(recall, "search_conversations", fail)
    monkeypatch.setattr(recall, "open_passage", fail)
    args = ["--workspace", secret, *installed_paths]
    for command in (["search-knowledge", "--query", "version"], ["expand-hit", "--hit-id", "synthetic-hit"]):
        with pytest.raises(SystemExit, match="[Ww]orkspace") as caught:
            cli.main([*command, *args])
        assert secret not in str(caught.value)
    assert cli.main(["recall", "version", *args]) == 2
    assert cli.main(["recall", "--open", "session#1", *args]) == 2
    assert secret not in capsys.readouterr().out


def test_workspace_rejects_relative_path_without_echo(installed_paths, capsys):
    path = "relative-do-not-print"
    args = ["--workspace", path, *installed_paths]
    for command in (["search-knowledge", "--query", "version"], ["expand-hit", "--hit-id", "synthetic-hit"]):
        with pytest.raises(SystemExit, match="absolute working directory") as caught:
            cli.main([*command, *args])
        assert path not in str(caught.value)
    assert cli.main(["recall", "version", *args]) == 2
    output = capsys.readouterr().out
    assert "absolute working directory" in output
    assert path not in output


def test_scoped_cli_searches_and_opens_only_the_selected_checkout(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ACS_CLAUDE_CONFIG", str(tmp_path / "absent.json"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "absent-codex"))
    monkeypatch.setattr(
        query_expansion, "build_cli_query_expander",
        lambda *args, **kwargs: pytest.fail("local workspace search started a model"),
    )
    raw_dir = tmp_path / "data/exports/raw"
    raw_dir.mkdir(parents=True)
    ledger = {}
    for session, cwd, value in (
        ("alpha-one", "D:/synthetic/alpha/Workspace", "14 ms"),
        ("alpha-two", "D:/synthetic/alpha/Workspace", "27 ms"),
        ("beta-one", "D:/synthetic/beta/Workspace", "81 ms"),
        ("beta-two", "D:/synthetic/beta/Workspace", "92 ms"),
    ):
        raw_path = raw_dir / f"{session}.json"
        raw_path.write_text(json.dumps({
            "session": {"id": session, "title": "Workspace", "cwd": cwd},
            "messages": [
                {"id": 1, "role": "user", "content": "What is the measured gateway latency?"},
                {"id": 2, "role": "assistant", "content": f"Gateway latency was {value}."},
            ],
        }), encoding="utf-8")
        ledger[session] = {
            "session_id": session, "status": "completed",
            "updated_at": "2026-12-01T01:00:00Z",
            "artifact_paths": {"raw_export_path": str(raw_path)},
        }
    ledger_path = tmp_path / "data/index/session_ledger.json"
    ledger_path.parent.mkdir()
    ledger_path.write_text(json.dumps({"session_finalize": ledger}), encoding="utf-8")
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "Workspace.md").write_text("# Gateway latency\n\nGateway latency was 99 ms.", encoding="utf-8")

    roots = ["--project-root", str(tmp_path), "--wiki-root", str(wiki)]
    args_alpha = ["--workspace", "d:/synthetic/alpha/Workspace", "--include-history", *roots]
    args_beta = ["--workspace", "D:/synthetic/beta/Workspace", *roots]
    search = ["search-knowledge", "--query", "gateway latency", "--json"]
    assert cli.main([*search, *roots]) == 0
    assert any(hit["source_type"] == "wiki" for hit in json.loads(capsys.readouterr().out))
    assert cli.main([*search, *args_alpha]) == 0
    assert json.loads(capsys.readouterr().out) == []

    conversation = [*search, "--mode", "conversation", "--per-session", "1"]
    assert cli.main([*conversation, *args_alpha]) == 0
    alpha_hits = json.loads(capsys.readouterr().out)
    assert {hit["provenance"][0].split("#")[0] for hit in alpha_hits} == {
        "conversation:alpha-one", "conversation:alpha-two",
    }
    assert cli.main([*conversation, *args_beta]) == 0
    beta_hits = json.loads(capsys.readouterr().out)
    assert {hit["provenance"][0].split("#")[0] for hit in beta_hits} == {
        "conversation:beta-one", "conversation:beta-two",
    }
    for hits, own, wrong, values in (
        (alpha_hits, args_alpha, args_beta, {"14 ms", "27 ms"}),
        (beta_hits, args_beta, args_alpha, {"81 ms", "92 ms"}),
    ):
        opened = []
        for hit in hits:
            expand = ["expand-hit", "--hit-id", hit["hit_id"]]
            assert cli.main([*expand, *own]) == 0
            opened.append(capsys.readouterr().out)
            with pytest.raises(SystemExit, match="requested workspace"):
                cli.main([*expand, *wrong])
            with pytest.raises(SystemExit, match="Repeat --workspace"):
                cli.main([*expand, *roots])
        assert all(any(value in detail for detail in opened) for value in values)

    assert cli.main(["recall", "gateway latency", "--json", "--per-session", "1", *args_alpha]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["wiki"] == []
    assert {hit["hit_id"] for hit in result["conversations"]} == {hit["hit_id"] for hit in alpha_hits}
    hit = next(hit for hit in result["conversations"] if hit["provenance"][0].startswith("conversation:alpha-one#"))
    reference = hit["provenance"][0].removeprefix("conversation:").replace("#passage=", "#")
    assert cli.main(["recall", "--open", reference, *args_alpha]) == 0
    assert "14 ms" in capsys.readouterr().out
    assert cli.main(["recall", "--open", reference, *args_beta]) == 2
    assert "14 ms" not in capsys.readouterr().out
