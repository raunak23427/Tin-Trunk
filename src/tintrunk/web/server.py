"""The web page and its small API. The server listens on this computer only."""

import hmac
import json
import secrets
import sqlite3
import threading
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any

from tintrunk import store
from tintrunk.errors import TinTrunkError
from tintrunk.pipeline import parse_day
from tintrunk.search import Filters, search

MAX_BODY = 10_000
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/logo.svg": ("logo.svg", "image/svg+xml"),
}


def _neighbors(con: sqlite3.Connection, cursor: int, *, earlier: bool) -> list[dict[str, Any]]:
    comparison, order = ("<", "DESC") if earlier else (">", "ASC")
    rows = con.execute(
        f"""SELECT m.id, a.name, m.sent_at, m.body
            FROM messages m JOIN aliases a ON a.id = m.alias_id
            WHERE m.chat_id = (SELECT chat_id FROM messages WHERE id = ?)
              AND (m.sent_at, m.id) {comparison} (SELECT sent_at, id FROM messages WHERE id = ?)
            ORDER BY m.sent_at {order}, m.id {order} LIMIT 11""",
        (cursor, cursor),
    )
    return [dict(id=i, sender=name, sent_at=ts, body=body) for i, name, ts, body in rows]


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, home: Path, port: int = 0) -> None:
        self.home = home
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", port), Handler)  # never all network interfaces


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 30

    def do_GET(self) -> None:
        if not self._host_is_ours():
            return
        # The page and its files hold no message, so they need no token.
        found = FILES.get(self.path.partition("?")[0])
        if not found:
            self._send(404, "tintrunk: not found")
            return
        name, kind = found
        self._send(200, resources.files(__package__).joinpath("static", name).read_bytes(), kind)

    def do_POST(self) -> None:
        if not self._host_is_ours():
            return
        if not hmac.compare_digest(
            self.headers.get("X-Trunk-Token", "").encode("latin-1", "replace"),
            self.server.token.encode(),
        ):
            self._send(401, "tintrunk: wrong session token, run tintrunk open again")
        elif self.headers.get("Origin") != f"http://{self.headers['Host']}":
            self._send(403, "tintrunk: the request must come from the Tin Trunk page")
        elif self.path == "/api/search":
            self._search()
        elif self.path == "/api/context":
            self._context()
        elif self.path == "/api/quit":
            self._send(204, "")
            threading.Thread(target=self.server.shutdown).start()
        else:
            self._send(404, "tintrunk: not found")

    def _host_is_ours(self) -> bool:
        """A website can point its own name at 127.0.0.1. The browser then sends that name."""
        port = self.server.server_address[1]
        if self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return True
        self._send(421, "tintrunk: unknown Host")
        return False

    def _read_body(self) -> dict[str, Any]:
        size = int(self.headers.get("Content-Length", ""))
        if not 0 <= size <= MAX_BODY:
            raise ValueError
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError
        return data

    def _context(self) -> None:
        try:
            data = self._read_body()
            left, right = data.get("before"), data.get("after")
            if type(left) is not int or type(right) is not int:
                raise ValueError
            if not (0 < left < 2**63 and 0 < right < 2**63):
                raise ValueError
        except ValueError:
            self._send(400, "tintrunk: the request is not valid")
            return
        with closing(store.connect(self.server.home)) as con:
            same_chat = con.execute(
                """SELECT 1 FROM messages l JOIN messages r ON l.chat_id = r.chat_id
                   WHERE l.id = ? AND r.id = ? AND (l.sent_at, l.id) <= (r.sent_at, r.id)""",
                (left, right),
            ).fetchone()
            if not same_chat:
                self._send(404, "tintrunk: message range not found")
                return
            before = _neighbors(con, left, earlier=True)
            after = _neighbors(con, right, earlier=False)
        answer = {
            "before": before[:10][::-1],
            "after": after[:10],
            "more": len(before) > 10 or len(after) > 10,
        }
        self._send(200, json.dumps(answer).encode(), "application/json")

    def _search(self) -> None:
        try:
            asked = {k: str(v) for k, v in self._read_body().items()}
            filters = Filters(
                asked.get("from", ""),
                asked.get("chat", ""),
                asked.get("app", ""),
                parse_day(asked["after"]) if asked.get("after") else None,
                parse_day(asked["before"]) if asked.get("before") else None,
            )
        except TinTrunkError as error:
            self._send(400, f"tintrunk: {error}")
            return
        except (ValueError, AttributeError):
            self._send(400, "tintrunk: the request is not valid")
            return
        with closing(store.connect(self.server.home)) as con:
            hits = search(con, asked.get("query", ""), filters, exact=bool(asked.get("exact")))
        answer = [{slot: getattr(hit, slot) for slot in hit.__dataclass_fields__} for hit in hits]
        self._send(200, json.dumps(answer).encode(), "application/json")

    def _send(self, code: int, body: str | bytes, kind: str = "text/plain; charset=utf-8") -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing, because a log can show what the user looked for."""


def run(home: Path, port: int, browser: bool) -> None:
    with Server(home, port) as server:
        link = f"http://127.0.0.1:{server.server_address[1]}/?token={server.token}"
        print(f"Tin Trunk is open at {link}\nPress Ctrl+C to stop.", flush=True)
        if browser:
            webbrowser.open(link)
        server.serve_forever()
