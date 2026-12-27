"""HTTP boundary, packaging surface, and CLI parity for the local console."""

import json
from http.client import HTTPConnection
from threading import Thread

import pytest

from agent_context_substrate.cli import main
from agent_context_substrate.ui import Console, ConsoleServer
from agent_context_substrate.ui_safe import check, mask


@pytest.fixture
def server(tmp_path):
    with ConsoleServer(Console(tmp_path, tmp_path / "wiki")) as service:
        thread = Thread(target=service.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield service
        finally:
            service.shutdown()
            thread.join()


def request(server, method="POST", path="/query", headers=None, **params):
    connection = HTTPConnection(*server.server_address, timeout=5)
    defaults = {"Origin": server.origin, "X-ACS": server.secret, "Content-Type": "application/json"}
    connection.request(method, path, json.dumps(params) if method == "POST" else None, headers={**defaults, **(headers or {})})
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response, data


def test_cli_and_ui_share_overview_without_writes(server, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("ACS_TOKEN_TELEMETRY_PATH", raising=False)
    assert server.server_address[0] == "127.0.0.1"
    assert main(["ui", "--json", "--project-root", str(tmp_path), "--wiki-root", str(tmp_path / "wiki")]) == 0
    expected = json.loads(capsys.readouterr().out)
    response, body = request(server, action="overview")
    assert response.status == 200 and json.loads(body) == expected
    assert expected["projects"] == [] and expected["verified"] is None
    for action in ["reviews", "operations", "memory"]:
        assert request(server, action=action)[0].status == 200
    assert not list(tmp_path.rglob("*"))
    for asset in ["/", "/ui.js", "/ui.css"]:
        response, content = request(server, "GET", asset)
        assert response.status == 200 and server.secret.encode() not in content
        assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
        assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "localhost"},
        {"Origin": "null"},
        {"Origin": ""},
        {"Origin": "https://example.org"},
        {"X-ACS": ""},
        {"X-ACS": "expired"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_foreign_requests_rejected(server, headers):
    assert request(server, headers=headers, action="overview")[0].status == 403


def test_no_file_or_write_endpoint(server):
    for path in ["/../ui.py", "/%2e%2e/secret", "/query", "/ui.js?x"]:
        assert request(server, "GET", path)[0].status == 404
    assert request(server, action="approve")[0].status == 404
    assert request(server, action="review", item="../private")[0].status == 404
    assert request(server, action="overview", project="../private")[0].status == 403
    assert request(server, action="memory", query="x" * 17000)[0].status == 413
    assert request(server, action="overview", root="other")[0].status == 400


def test_no_traversal_or_secrets(tmp_path):
    for path in [tmp_path / "../outside", tmp_path / "file:stream", tmp_path.parent / "outside"]:
        with pytest.raises(PermissionError):
            check(path, tmp_path)
    text = mask('{"api_key":"private test"} user@example.com Bearer private /home/user/secret')
    assert "private" not in text and "example.com" not in text and "/home" not in text
