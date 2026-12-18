from __future__ import annotations

import json

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.promotions import PromotionCandidate
from agent_context_substrate.wiki_page_body import (
    mentioned_pages,
    merge_revision,
    page_summary,
    parse_page_body,
    render_page_body,
    rewrite_page_body,
    same_statement,
)
from agent_context_substrate.wiki_patches import plan_wiki_patch_proposal
from agent_context_substrate.wiki_registration import upsert_page_index_entry
from agent_context_substrate.wiki_tidy import apply_wiki_tidy, plan_wiki_tidy


def _evidence(session: str, *numbers: int) -> list[str]:
    return [
        *[f"claim:{session}-claim-{number}" for number in numbers],
        f"packet:{session}#{session}-micro-1",
        f"hermes-session:{session}#messages=1,2",
    ]


def _old_block(session: str, *claims: str) -> str:
    refs = "\n".join(f"- `{ref}`" for ref in _evidence(session, *range(1, len(claims) + 1)))
    bullets = "\n".join(f"- {claim}" for claim in claims)
    return f"## Current Understanding\n\n{bullets}\n\n## Sources and Evidence\n{refs}\n"


OLD_PAGE = (
    "---\ntitle: Widget\nlang: ko\ntype: knowledge\nsources: []\n---\n# Widget\n\n"
    + _old_block("s1", "그래프는 997px 아래에서 시작한다.", "배포는 아직 하지 않았다.")
    + "\n## Related Pages\n\n- [[Unrelated]]\n\n"
    + _old_block("s2", "다른 세션의 사실이다.")
    + "\n"
    + _old_block("s1", "그래프는 1200px 아래에서 시작한다.")
)


def _candidate(number: int, text: str, status: str = "pending", session: str = "s1") -> PromotionCandidate:
    return PromotionCandidate(
        candidate_id=f"{session}-candidate-{number}",
        packet_id=session,
        kind="wiki_update",
        target_page="Widget",
        reason="r",
        evidence=_evidence(session, number),
        proposed_change=text,
        proposed_action="update_existing",
        confidence=0.9,
        status=status,
    )


def test_appended_blocks_become_one_current_section() -> None:
    after = rewrite_page_body(OLD_PAGE, language="ko")

    assert after.count("## 현재 이해") == 1
    assert after.count("## 출처와 근거") == 1
    assert "Current Understanding" not in after
    current, earlier = after.split("## 이전 기록")
    assert "1200px" in current and "다른 세션의 사실이다." in current
    assert "997px" in earlier and "배포는 아직" in earlier
    assert "claim:" not in after
    assert rewrite_page_body(after, language="ko") == after


def test_human_text_survives_rewrite_and_merge() -> None:
    body = (
        "# T\n\n> 정의 한 줄.\n\nIntro.\n\n## 현재 이해\n\nMy own words.\n\n- fact[^1]\n  - detail\n\n"
        "## 이전 기록\n\nI wrote this.\n\n## 메모\n\n```\n## not a heading\n```\n\n"
        "## 출처와 근거\n\n- a book\n\n[^1]: `packet:s1`\n[^9]: personal footnote\n"
    )
    page = parse_page_body(body)
    merge_revision(page, texts=["새 사실"], evidence=_evidence("s2", 1))
    after = render_page_body(page, language="ko")

    for text in ("> 정의 한 줄.", "Intro.", "My own words.", "  - detail", "I wrote this.", "## not a heading", "- a book", "[^9]: personal footnote"):
        assert text in after
    assert "- 새 사실" in after


def test_unknown_footnote_stays_in_the_text() -> None:
    after = rewrite_page_body("# T\n\n## 현재 이해\n\n- fact[^7]\n", language="ko")
    assert "- fact[^7]" in after


def test_statement_supported_by_another_session_is_not_demoted() -> None:
    page = parse_page_body("# T\n")
    merge_revision(page, texts=["shared fact"], evidence=_evidence("s1", 1))
    merge_revision(page, texts=["shared fact"], evidence=_evidence("s2", 1))
    merge_revision(page, texts=["something else"], evidence=_evidence("s1", 1))
    assert [item.text for item in page.current] == ["something else", "shared fact"]
    assert page.current[1].sources == ["s2"]
    assert page.earlier == []


def test_different_numbers_are_different_statements() -> None:
    assert not same_statement("The graph starts at 997px from the top.", "The graph starts at 998px from the top.")
    assert same_statement("The `graph` starts at 997px.", "the graph starts at 997px.")


def test_mentioned_pages_needs_a_real_mention() -> None:
    pages = ["MIC", "MIC Platform", "THD", "Widget"]
    assert mentioned_pages(["MIC Platform에서 확인했다."], pages, exclude="Widget") == ["MIC Platform"]
    assert mentioned_pages(["MICROPHONE"], pages, exclude="Widget") == []


def test_planner_replaces_the_sessions_old_statements(tmp_path) -> None:
    (tmp_path / "Widget.md").write_text(rewrite_page_body(OLD_PAGE, language="ko"), encoding="utf-8")
    held_back = _candidate(2, "배포는 이미 끝났다.", status="applied")
    chosen = _candidate(1, "그래프는 1300px 아래에서 시작한다.")

    proposal = plan_wiki_patch_proposal(
        packet_id="s1", candidates=[chosen], packet_candidates=[chosen, held_back], wiki_root=tmp_path, write_mode="flexible"
    )

    after = proposal.operations[0].diff["after"]
    current, earlier = after.split("## 이전 기록")
    assert "1300px" in current and "다른 세션의 사실이다." in current
    assert "1200px" in earlier and "997px" in earlier


def test_applied_statements_of_the_same_packet_stay_current(tmp_path) -> None:
    first = _candidate(1, "첫 번째 사실이다.")
    plan = plan_wiki_patch_proposal(packet_id="s1", candidates=[first], wiki_root=tmp_path, write_mode="flexible")
    (tmp_path / "Widget.md").write_text(plan.operations[0].diff["after"], encoding="utf-8")

    applied = _candidate(1, "첫 번째 사실이다.", status="applied")
    second = _candidate(2, "두 번째 사실이다.")
    plan = plan_wiki_patch_proposal(
        packet_id="s1", candidates=[applied, second], wiki_root=tmp_path, write_mode="flexible"
    )

    after = plan.operations[0].diff["after"]
    assert "첫 번째" in after and "두 번째" in after
    assert "## 이전 기록" not in after


def test_index_keeps_one_line_per_page_and_personal_text(tmp_path) -> None:
    index = tmp_path / "index.md"
    generated = "Claim atom s1-claim-1 may update durable wiki knowledge."
    index.write_text(f"# I\n\n## A\n- [[W]] — {generated}\n- [[W]] — {generated}\n- [[P]] — my text\n", encoding="utf-8")

    upsert_page_index_entry(index, "## A", slug="W", summary="first")
    upsert_page_index_entry(index, "## A", slug="W", summary="second", previous_summary="first")
    upsert_page_index_entry(index, "## A", slug="P", summary="generated")

    text = index.read_text(encoding="utf-8")
    assert text.count("[[W]]") == 1 and "- [[W]] — second" in text
    assert "- [[P]] — my text" in text and text.count("[[P]]") == 1


@pytest.fixture
def wiki(tmp_path) -> HarnessPaths:
    root = tmp_path / "wiki"
    root.mkdir()
    (root / "Widget.md").write_bytes(OLD_PAGE.replace("\n", "\r\n").encode("utf-8"))
    (root / "Mine.md").write_text("# Mine\n\nHand written.\n", encoding="utf-8")
    (root / "index.md").write_text(
        "# I\n\n- [[Widget]] — Claim atom s1-claim-1 may update durable wiki knowledge.; Cl...\n"
        "- [[Widget]] — Claim atom s2-claim-1 may update durable wiki knowledge.; Cl...\n",
        encoding="utf-8",
    )
    log = tmp_path / "data" / "wiki_patches" / "applied.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(
        json.dumps({"target": "Widget.md", "packet_id": "s1", "created_at": "2026-08-21T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    return HarnessPaths(project_root=tmp_path, wiki_root=root)


def test_tidy_backs_up_then_rewrites_once(wiki) -> None:
    page = wiki.wiki_root / "Widget.md"
    original = page.read_bytes()

    plan, backup = apply_wiki_tidy(wiki, definitions={"Widget": "측정 화면 부품."})

    assert [change.path.name for change in plan.pages] == ["Widget.md"]
    assert (backup / "Widget.md").read_bytes() == original
    raw = page.read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n")
    text = page.read_text(encoding="utf-8")
    assert "> 측정 화면 부품." in text and "2026-08-21" in text and "[[Unrelated]]" not in text
    index = (wiki.wiki_root / "index.md").read_text(encoding="utf-8")
    assert index.count("[[Widget]] — 측정 화면 부품.") == 1 and index.count("[[Widget]]") == 1
    assert plan_wiki_tidy(wiki, definitions={"Widget": "다른 정의"}).changes == []


def test_definitions_added_later_reach_the_index(wiki) -> None:
    apply_wiki_tidy(wiki)
    assert "1200px" in (wiki.wiki_root / "index.md").read_text(encoding="utf-8")
    apply_wiki_tidy(wiki, definitions={"Widget": "측정 화면 부품."})
    assert "- [[Widget]] — 측정 화면 부품." in (wiki.wiki_root / "index.md").read_text(encoding="utf-8")


def test_tidy_restores_pages_when_a_write_fails(wiki, monkeypatch) -> None:
    import agent_context_substrate.wiki_tidy as module

    page = wiki.wiki_root / "Widget.md"
    original = page.read_bytes()
    real = module._write_atomic

    def fail_on_index(path, content) -> None:
        if path.name == "index.md" and b"may update durable" not in content:
            raise OSError("disk full")
        real(path, content)

    monkeypatch.setattr(module, "_write_atomic", fail_on_index)
    with pytest.raises(OSError):
        apply_wiki_tidy(wiki)
    assert page.read_bytes() == original


def test_tidy_command_previews_by_default(wiki, capsys) -> None:
    before = (wiki.wiki_root / "Widget.md").read_bytes()
    command = ["wiki-tidy", "--project-root", str(wiki.project_root), "--wiki-root", str(wiki.wiki_root)]

    assert main(command) == 0
    assert "dry_run=true" in capsys.readouterr().out
    assert (wiki.wiki_root / "Widget.md").read_bytes() == before

    assert main([*command, "--yes"]) == 0
    assert "backup=" in capsys.readouterr().out
    assert (wiki.wiki_root / "Widget.md").read_bytes() != before


def test_page_summary_prefers_the_definition() -> None:
    assert page_summary("# T\n\n> What it is.\n\n## Current Understanding\n\n- fact\n") == "What it is."
    assert page_summary("# T\n\n## Current Understanding\n\n- fact\n") == "fact"
