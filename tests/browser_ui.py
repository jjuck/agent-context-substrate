"""Opt-in browser integration. Run explicitly with pytest and Playwright + Chrome."""

from threading import Thread

import pytest
from playwright.sync_api import sync_playwright
from test_ui_memory import _write, scoped_memory  # noqa: F401

from agent_context_substrate.ui import Console, ConsoleServer


@pytest.mark.usefixtures("scoped_memory")
@pytest.mark.parametrize(("width", "height"), [(1380, 920), (390, 844)])
def test_console_browser(tmp_path, width, height, monkeypatch):
    monkeypatch.delenv("ACS_TOKEN_TELEMETRY_PATH", raising=False)
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "Hooks.md").write_text("# Hooks\n\n## Test\n<script>alert(1)</script>\n", encoding="utf-8")
    data = tmp_path / "data"
    _write(
        data / "wiki_compile/drafts/hooks.json",
        {"page": "Hooks", "body": "New version", "sources": ["codex-thread:a#messages=3"]},
    )
    _write(data / "wiki_compile/issues/hooks.json", {"page": "Hooks", "status": "waiting"})
    _write(
        data / "index/token_telemetry.jsonl",
        {
            "schema_version": 1,
            "provider": "test",
            "stage": "wiki_judge",
            "kind": "llm_attempt",
            "model": "partial",
            "input_tokens": 6,
        },
    )

    def snapshot():
        return {f: f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()}

    before = snapshot()
    with ConsoleServer(Console(tmp_path, wiki)) as server, sync_playwright() as pw:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            browser = pw.chromium.launch(channel="chrome")
            page = browser.new_page(viewport={"width": width, "height": height})
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def visible(selector):
                page.locator(selector).wait_for()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

            page.goto(server.origin + "/#" + server.secret)
            visible(".metrics")
            assert page.url == server.origin + "/"
            page.keyboard.press("/")
            assert page.locator("input").evaluate("n=>n===document.activeElement")
            page.keyboard.type("queue")
            page.keyboard.press("Enter")
            for step in ("memory", "reviews"):
                if step == "reviews":
                    page.locator("nav button").nth(2).click()
                    visible(".diff")
                    assert page.locator(".markdown script").count() == 0
                    page.get_by_text("Markdown 파일 보기").click()
                    assert "<script>" in page.locator("dialog").inner_text()
                    page.keyboard.press("Escape")
                visible(".primary")
                assert "Fixed the hook" not in page.locator("body").inner_text()
                page.locator(".primary").click()
                visible("dialog")
                text = page.locator("dialog").inner_text()
                assert "Fixed the hook" in text and "secret-example" not in text
                page.keyboard.press("Escape")
            page.locator("nav button").nth(3).click()
            visible("tbody")
            assert "미상" in page.locator("tbody").inner_text()
            page.reload()
            visible(".metrics")
            assert not errors
            browser.close()
        finally:
            server.shutdown()
            thread.join()
    assert before == snapshot()
