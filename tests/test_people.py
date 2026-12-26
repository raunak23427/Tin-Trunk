import sqlite3
from pathlib import Path

import pytest
import trunkgen

from tintrunk import pipeline, store
from tintrunk.cli import main
from tintrunk.search import Filters, search


def add_chat(con: sqlite3.Connection, path: Path, app: str, *names: str) -> None:
    export = trunkgen.whatsapp if app == "whatsapp" else trunkgen.instagram
    lines = [(trunkgen.START, name, "meeting") for name in names]
    path.write_bytes(trunkgen.zipped(export(path.stem, lines)))
    pipeline.add(con, path)


def test_merge_and_split(con: sqlite3.Connection, tmp_path: Path) -> None:
    add_chat(con, tmp_path / "one.zip", "whatsapp", "Asha", "Other")
    add_chat(con, tmp_path / "two.zip", "instagram", "runner")
    cli = ["--home", str(tmp_path / "home"), "people"]
    original = con.execute("SELECT * FROM messages ORDER BY id").fetchall()
    assert main([*cli, "merge", "Asha", "runner"]) == 0
    assert con.execute("SELECT * FROM messages ORDER BY id").fetchall() == original
    assert main([*cli, "merge", "runner", "Asha"]) == 1
    assert main([*cli, "merge", "Asha", "unknown"]) == 1
    add_chat(con, tmp_path / "three.zip", "instagram", "runner")
    for name in ("Asha", "runner"):
        hits = search(con, "meeting", Filters(name))
        assert sorted(hit.sender for hit in hits) == ["Asha", "runner", "runner"]

    assert main([*cli, "merge", "Other", "Asha"]) == 0
    assert len(search(con, "meeting", Filters("Other"))) == 4
    assert main([*cli, "split"]) == 0
    assert len(search(con, "meeting", Filters("Other"))) == 1
    assert len(search(con, "meeting", Filters("Asha"))) == 3
    assert main([*cli, "split"]) == 0
    assert len(search(con, "meeting", Filters("Asha"))) == 1
    assert main([*cli, "split"]) == 1


def test_choose_person(
    con: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    add_chat(con, tmp_path / "one.zip", "whatsapp", "Asha", "Other")
    add_chat(con, tmp_path / "two.zip", "instagram", "Asha")
    cmd = ["--home", str(tmp_path / "home"), "people", "merge", "Other", "Asha"]
    monkeypatch.setattr("builtins.input", lambda _: "0")
    assert main(cmd) == 1
    assert len(search(con, "meeting", Filters("Other"))) == 1
    monkeypatch.setattr("builtins.input", lambda _: "1")
    assert main(cmd) == 0
    output = capsys.readouterr().out
    assert "instagram" in output and "whatsapp" in output
    assert sorted(h.app for h in search(con, "meeting", Filters("Other"))) == [
        "instagram",
        "whatsapp",
    ]


def test_forget_does_not_restore_names(con: sqlite3.Connection, tmp_path: Path) -> None:
    add_chat(con, tmp_path / "one.zip", "whatsapp", "Asha", "Other")
    add_chat(con, tmp_path / "two.zip", "instagram", "runner")
    cli = ["--home", str(tmp_path / "home")]
    assert main([*cli, "people", "merge", "Asha", "Other"]) == 0
    assert main([*cli, "people", "merge", "Asha", "runner"]) == 0
    assert main([*cli, "forget", "two", "--yes"]) == 0
    assert main([*cli, "people", "split"]) == 0
    assert len(search(con, "meeting", Filters("Asha"))) == 1
    assert not search(con, "meeting", Filters("runner"))
    assert not con.execute("PRAGMA foreign_key_check").fetchall()
    assert main([*cli, "people", "merge", "Asha", "Other"]) == 0
    assert main([*cli, "forget", "Other", "--person", "--yes"]) == 0
    assert main([*cli, "people", "split"]) == 1
    assert not con.execute("SELECT * FROM person_merges").fetchall()


def test_forget_original_name(con: sqlite3.Connection, tmp_path: Path) -> None:
    add_chat(con, tmp_path / "one.zip", "whatsapp", "Asha")
    add_chat(con, tmp_path / "two.zip", "instagram", "runner")
    cli = ["--home", str(tmp_path / "home")]
    assert main([*cli, "people", "merge", "Asha", "runner"]) == 0
    assert main([*cli, "forget", "one", "--yes"]) == 0
    assert con.execute("SELECT name FROM people").fetchall() == [("runner",)]
    assert main([*cli, "people", "split"]) == 1


def test_changed_during_prompt(
    con: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_chat(con, tmp_path / "one.zip", "whatsapp", "Asha", "Other")
    add_chat(con, tmp_path / "two.zip", "instagram", "Asha")

    def choose(prompt: str) -> str:
        add_chat(con, tmp_path / "three.zip", "whatsapp", "Someone")
        return "1"

    monkeypatch.setattr("builtins.input", choose)
    assert main(["--home", str(tmp_path / "home"), "people", "merge", "Other", "Asha"]) == 1
    assert len(search(con, "meeting", Filters("Other"))) == 1


def test_upgrade_and_rollback(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    con = sqlite3.connect(home / store.FILE, isolation_level=None)
    try:
        con.executescript(store.MIGRATIONS[0] + "PRAGMA user_version = 1;")
        add_chat(con, tmp_path / "one.zip", "whatsapp", "Asha", "Other")
        con.execute(
            """CREATE TRIGGER fail BEFORE DELETE ON people BEGIN
               SELECT RAISE(ABORT, 'test interrupted merge'); END"""
        )
        cmd = ["--home", str(home), "people", "merge", "Asha", "Other"]
        assert main(cmd) == 1
        assert not con.execute("SELECT * FROM person_merges").fetchall()
        assert len(search(con, "meeting", Filters("Asha"))) == 1
        con.execute("DROP TRIGGER fail")
        assert main(cmd) == 0
        assert len(search(con, "meeting", Filters("Asha"))) == 2
    finally:
        con.close()
