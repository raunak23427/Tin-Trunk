"""One test or more for each safety rule in docs/project-plan.md."""

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
import trunkgen

from tintrunk import export, forget, pipeline, store
from tintrunk.cli import main, printable
from tintrunk.errors import TinTrunkError
from tintrunk.web.server import Server


# Rule 1: no network.
def test_no_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_: object, **__: object) -> None:
        raise AssertionError("the program opened a connection")

    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    path = tmp_path / "x.zip"
    path.write_bytes(trunkgen.zipped(trunkgen.whatsapp("Asha", trunkgen.CHAT)))
    home = ["--home", str(tmp_path / "home")]
    assert main([*home, "add", str(path)]) == 0
    assert main([*home, "find", "kal milte"]) == 0


# Rule 2: local web page only.
@pytest.fixture
def server(filled: sqlite3.Connection, tmp_path: Path) -> Iterator[Server]:
    with Server(tmp_path / "home") as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        yield server
        server.shutdown()
        thread.join()


def ask(server: Server, method: str = "POST", path: str = "/api/search", **headers: str) -> int:
    return send(server, method, path, headers)[0]


def send(
    server: Server, method: str, path: str, headers: dict[str, str], body: str = '{"query": "img"}'
) -> tuple[int, str, http.client.HTTPMessage]:
    port = server.server_address[1]
    host = f"127.0.0.1:{port}"
    defaults = {"Host": host, "Origin": f"http://{host}", "X-Trunk-Token": server.token}
    changed = {k.replace("_", "-"): v for k, v in headers.items()}
    con = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    con.request(method, path, body, defaults | changed)
    answer = con.getresponse()
    text = answer.read().decode()
    con.close()
    return answer.status, text, answer.headers


def test_web_page_is_local(server: Server) -> None:
    assert server.server_address[0] == "127.0.0.1"
    assert ask(server) == 200
    assert ask(server, Host="evil.example") == 421
    assert ask(server, "GET", "/", Host="evil.example") == 421
    assert ask(server, X_Trunk_Token="wrong") == 401
    assert ask(server, Origin="http://evil.example") == 403
    assert ask(server, "GET", "/../store.py") == 404
    assert send(server, "POST", "/api/search", {}, "[]")[0] == 400
    assert send(server, "POST", "/api/search", {}, '{"after": "x"}')[0] == 400
    assert send(server, "POST", "/api/search", {}, " " * 20_000)[0] == 400


# Rule 3: show message text as text.
def test_context(server: Server, filled: sqlite3.Connection) -> None:
    path = "/api/context"
    assert ask(server, path=path, X_Trunk_Token="wrong") == 401
    for bad in ("[]", "{}", '{"before": true, "after": 1}', '{"before": 1, "after": -1}'):
        assert send(server, "POST", path, {}, bad)[0] == 400

    filled.execute("INSERT INTO chats VALUES (90, 'test', 'Empty')")
    filled.execute("INSERT INTO chats VALUES (91, 'test', 'Other')")
    for i in range(100, 126):
        filled.execute(
            """INSERT INTO messages
               (id, chat_id, alias_id, import_id, sent_at, body, search_key, fingerprint)
               SELECT ?, ?, alias_id, import_id, 42, 'test', 'test', randomblob(16)
               FROM messages LIMIT 1""",
            (i, 91 if i == 111 else 90),
        )
    filled.commit()

    def page(before: int, after: int, expected: int = 200) -> dict[str, list[dict[str, int]]]:
        body = json.dumps({"before": before, "after": after})
        status, text, _ = send(server, "POST", path, {}, body)
        assert status == expected
        return dict(json.loads(text)) if status == 200 else {}

    page(111, 112, 404)
    page(999, 999, 404)
    first = page(112, 112)
    assert [m["id"] for m in first["before"]] == list(range(101, 111))
    assert [m["id"] for m in first["after"]] == list(range(113, 123))
    last = page(101, 122)
    assert [m["id"] for m in last["before"]] == [100]
    assert [m["id"] for m in last["after"]] == [123, 124, 125]
    assert page(100, 125) == {"before": [], "after": [], "more": False}


def test_message_is_never_html(server: Server) -> None:
    _, text, headers = send(server, "POST", "/api/search", {})
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert json.loads(text)[0]["body"].startswith("<img src=x")
    code = send(server, "GET", "/app.js", {})[1]
    code = "\n".join(line for line in code.splitlines() if not line.startswith("//"))
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in code


def test_message_cannot_control_the_terminal() -> None:
    assert printable("a\x1b[2Jb\nc\x9b") == "a [2Jb c "


# Rule 4: do not trust the ZIP.
@pytest.mark.parametrize("name", ["../a.txt", "a/../../b", "/etc/x", "C:/x", "..\\x"])
def test_zip_path(tmp_path: Path, name: str) -> None:
    (tmp_path / "x.zip").write_bytes(trunkgen.zipped({name: b""}))
    with pytest.raises(TinTrunkError, match="leaves its folder"):
        export.Export(tmp_path / "x.zip")


def test_zip_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "x.zip"
    path.write_bytes(trunkgen.zipped({"a.txt": b"\n" * 5000, "b.txt": b"x" * 5000}))
    with export.Export(path) as e:
        monkeypatch.setattr(export, "MAX_READ", 1000)
        with pytest.raises(TinTrunkError, match="too large when it is unpacked"):
            list(e.lines("a.txt"))
    monkeypatch.setattr(export, "MAX_READ", 1 << 20)
    with export.Export(path) as e:
        monkeypatch.setattr(export, "MAX_LINE", 1000)
        with pytest.raises(TinTrunkError, match="b.txt, line 1: the line is too long"):
            list(e.lines("b.txt"))
        monkeypatch.setattr(export, "MAX_JSON", 1000)
        with pytest.raises(TinTrunkError, match="too large to load"):
            e.json("b.txt")
    monkeypatch.setattr(export, "MAX_FILES", 1)
    with pytest.raises(TinTrunkError, match="more than 1 files"):
        export.Export(path)


# Rule 5: private file permissions.
def test_database_is_private(con: sqlite3.Connection, tmp_path: Path) -> None:
    file = tmp_path / "home" / store.FILE
    if sys.platform == "win32":
        shown = subprocess.run(["icacls", file], capture_output=True, text=True, check=True).stdout
        user = subprocess.run(["whoami"], capture_output=True, text=True, check=True).stdout
        entries = [line for line in shown.replace(str(file), "").splitlines() if ":(" in line]
        assert len(entries) == 1
        assert entries[0].strip().lower().startswith(user.strip().lower() + ":")
    else:
        assert os.stat(file).st_mode & 0o777 == 0o600
        assert os.stat(file.parent).st_mode & 0o777 == 0o700


@pytest.mark.skipif(sys.platform != "win32", reason="icacls is a Windows tool")
def test_open_folder_becomes_private(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["icacls", home, "/grant", "*S-1-1-0:(OI)(CI)F"], check=True)  # everyone
    store.connect(home).close()
    shown = subprocess.run(["icacls", home / store.FILE], capture_output=True, text=True).stdout
    assert shown.count(":(") == 1


def test_folder_with_other_files_is_refused(tmp_path: Path) -> None:
    (tmp_path / "photo.jpg").touch()
    with pytest.raises(TinTrunkError, match="other files"):
        store.connect(tmp_path)


# Rule 6: no message text in logs.
def test_error_has_no_message_text(con: sqlite3.Connection, tmp_path: Path) -> None:
    name = "inbox/a/message_1.json"
    for data in (b'{"title": "SECRET', b'{"title": "SECRET", "messages": [{"content": "SECRET"}]}'):
        (tmp_path / "x.zip").write_bytes(trunkgen.zipped({name: data}))
        with pytest.raises(TinTrunkError) as error:
            pipeline.add(con, tmp_path / "x.zip")
        assert str(error.value).startswith(name)
        assert "SECRET" not in str(error.value)
        assert error.value.__suppress_context__


def test_server_logs_nothing(server: Server, capfd: pytest.CaptureFixture[str]) -> None:
    ask(server, "GET", "/?token=SECRET")
    assert capfd.readouterr() == ("", "")


# Rule 7: synthetic test data only.
def test_only_generated_test_files() -> None:
    root = Path(__file__).parent
    for path in root.rglob("*"):
        if path.is_file() and path.suffix not in (".py", ".pyc"):
            assert b"trunkgen" in path.read_bytes(), f"{path} does not come from trunkgen"


# Rule 8: real delete.
@pytest.mark.parametrize("person", [False, True])
def test_forget_leaves_nothing(filled: sqlite3.Connection, tmp_path: Path, person: bool) -> None:
    second = tmp_path / "WhatsApp Chat with Zed.txt"
    second.write_text("14/03/25, 9:05 pm - Zed: xylophone secret\n", encoding="utf-8")
    pipeline.add(filled, second)
    pipeline.add(filled, second)  # an import without new messages also holds the file name
    if person:
        forget.forget(filled, forget.PERSON, forget.find_person(filled, "Zed"))
    else:
        forget.forget(filled, forget.CHAT, forget.find_chat(filled, "Zed"))
    data = b"".join(p.read_bytes() for p in (tmp_path / "home").iterdir())
    assert b"xylophone" not in data and b"Zed" not in data
    assert b"kal milte" in data  # the other chat stays
    assert filled.execute("SELECT count(*) FROM messages").fetchone()[0] == len(trunkgen.CHAT)


def test_forget_asks_first(
    filled: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert main(["--home", str(tmp_path / "home"), "forget", "Asha"]) == 1
    assert filled.execute("SELECT count(*) FROM messages").fetchone()[0] == len(trunkgen.CHAT)
    assert main(["--home", str(tmp_path / "home"), "forget", "Asha", "--yes"]) == 0
    assert filled.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
