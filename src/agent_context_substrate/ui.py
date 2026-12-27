"""Read-only console. Only the launch URL fragment carries the per-process secret."""

from __future__ import annotations

import json
import secrets
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .safe_paths import safe_artifact_stem, is_safe_wiki_page_path
from .ui_memory import evidence, memory
from .ui_ops import operations
from .ui_review import review, review_evidence, reviews
from .ui_safe import check

_ASSETS = Path(__file__).parent / "assets/ui"
_PUBLIC = {"/": ("index.html", "text/html"), "/ui.css": ("ui.css", "text/css"), "/ui.js": ("ui.js", "text/javascript")}


@dataclass(frozen=True)
class Console:
    root: Path
    wiki: Path
    scope: str | None = None

    def projects(self) -> list[str]:
        folder = check(self.root / "data/memory", self.root)
        result = []
        for path in sorted(folder.glob("*.json")):
            if self.scope and self.scope != path.stem:
                continue
            try:
                if check(path, self.root).is_file() and safe_artifact_stem(path.stem) == path.stem:
                    result.append(path.stem)
            except (ValueError, PermissionError):
                continue
        return result

    def query(self, action: str, project: str = "", item: str = "", query: str = "") -> dict:
        check(self.root / "data", self.root)
        check(self.wiki, self.wiki)
        if action == "operations":
            return operations(self.root)
        if action == "reviews":
            return {"items": reviews(self.root, self.wiki)}
        if action == "review":
            result = review(self.root, self.wiki, item)
            if result.get("file"):
                path = check(self.wiki / result["file"], self.wiki)
                if not is_safe_wiki_page_path(path, self.wiki) or not path.is_file():
                    raise PermissionError
                result["vault"] = self.wiki.name
            return result
        if action == "review-evidence":
            return {"text": review_evidence(self.root, self.wiki, item)}
        projects = self.projects()
        if project and project not in projects:
            raise PermissionError
        project = project or next(iter(projects), "")
        if action == "evidence" and project:
            return {"text": evidence(self.root, project, item)}
        if action not in ("overview", "memory"):
            raise KeyError
        result = memory(self.root, project, query) if project else {"tasks": [], "events": [], "verified": None}
        if action == "overview":
            result.update(projects=projects, project=project, ops=operations(self.root))
        return result


class ConsoleServer(ThreadingHTTPServer):
    def __init__(self, console: Console, port: int = 0):
        super().__init__(("127.0.0.1", port), Handler)
        self.console = console
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.authority
        self.secret = secrets.token_urlsafe(32)


class Handler(BaseHTTPRequestHandler):
    server: ConsoleServer
    timeout = 8

    def log_message(self, *args):
        pass  # No request targets or identifiers in logs.

    def reply(self, status, body=b"{}", mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        return (
            self.headers.get_all("Host") == [self.server.authority]
            and self.headers.get_all("Origin", [self.server.origin]) == [self.server.origin]
            and self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")
        )

    def do_GET(self):
        if not self.allowed():
            return self.reply(403)
        if self.path not in _PUBLIC:
            return self.reply(404)
        name, mime = _PUBLIC[self.path]
        self.reply(200, (_ASSETS / name).read_bytes(), mime)

    def do_POST(self):
        # Closing a socket with unread input can reset the connection on Windows
        # before the client receives a rejection. Buffer only a bounded request,
        # and never parse its contents before authenticating the session.
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = self.rfile.read(length) if 0 < length <= 65536 and "Transfer-Encoding" not in self.headers else b""
        except (OSError, ValueError):
            return self.reply(400)
        if (
            not self.allowed()
            or self.path != "/query"
            or not self.headers.get("Origin")
            or not secrets.compare_digest(self.headers.get("X-ACS", "").encode(), self.server.secret.encode())
        ):
            return self.reply(403)
        if self.headers.get_content_type() != "application/json" or "Transfer-Encoding" in self.headers:
            return self.reply(400)
        try:
            if not 0 < length <= 16384:
                return self.reply(413)
            args = json.loads(payload)
            if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
                return self.reply(400)
            result = self.server.console.query(**args)
            body = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        except PermissionError:
            return self.reply(403)
        except (FileNotFoundError, KeyError):
            return self.reply(404)
        except (ValueError, TypeError, RecursionError):
            return self.reply(400)
        except Exception:
            # Never echo local paths, backend exceptions or raw records.
            return self.reply(500)
        self.reply(200, body)


def run(args) -> int:
    console = Console(Path(args.project_root).resolve(), Path(args.wiki_root).resolve(), args.memory_project)
    if args.memory_project and args.memory_project not in console.projects():
        raise SystemExit("Unknown memory project")
    if args.json:
        if args.json == "evidence" and not args.memory_project:
            raise SystemExit("Specify --memory-project to open evidence")
        try:
            result = console.query(args.json, item=args.item, query=args.query)
        except (KeyError, ValueError, OSError) as exc:
            raise SystemExit("Console record unavailable or outside scope") from exc
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if not 0 <= args.port <= 65535:
        raise SystemExit("Invalid port")
    with ConsoleServer(console, args.port) as server:
        url = f"{server.origin}/#{server.secret}"
        print(f"ACS • read-only (private URL, Ctrl+C to stop)\n{url}", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
