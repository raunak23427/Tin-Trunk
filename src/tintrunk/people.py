"""Join people without changing messages. Undo joins in reverse order."""

import sqlite3

from tintrunk.errors import TinTrunkError


def choices(con: sqlite3.Connection, name: str) -> dict[int, list[str]]:
    apps: dict[int, list[str]] = {}
    for person, app in con.execute(
        "SELECT person_id, app FROM aliases WHERE name = ? ORDER BY app", (name,)
    ):
        apps.setdefault(person, []).append(app)
    if not apps:
        raise TinTrunkError(f"no person named {name}")
    return apps


def version(con: sqlite3.Connection) -> int:
    return int(con.execute("PRAGMA data_version").fetchone()[0])


def merge(con: sqlite3.Connection, keep: int, move: int, expected_version: int) -> None:
    if keep == move:
        raise TinTrunkError("both names already belong to the same person")
    with con:
        con.execute("BEGIN IMMEDIATE")
        # An interactive choice can take a while. Do not hold a write lock while asking.
        if version(con) != expected_version:
            raise TinTrunkError("the database changed while choosing names, please try again")
        # Keep both sides so split can skip a merge if forget removed either side.
        con.execute(
            """INSERT INTO person_merges (merge_id, alias_id, moved, preferred)
               SELECT (SELECT coalesce(max(merge_id), 0) + 1 FROM person_merges),
                      a.id, a.person_id = ?, a.name = p.name
               FROM aliases a JOIN people p ON p.id = a.person_id WHERE a.person_id IN (?, ?)""",
            (move, keep, move),
        )
        con.execute("UPDATE aliases SET person_id = ? WHERE person_id = ?", (keep, move))
        con.execute("DELETE FROM people WHERE id = ?", (move,))


def split(con: sqlite3.Connection) -> None:
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT merge_id FROM person_merges GROUP BY merge_id
               HAVING min(moved) != max(moved) ORDER BY merge_id DESC LIMIT 1"""
        ).fetchone()
        if not row:
            raise TinTrunkError("no merge to undo")
        person = con.execute(
            """INSERT INTO people (name)
               SELECT a.name FROM person_merges m JOIN aliases a ON a.id = m.alias_id
               WHERE m.merge_id = ? AND m.moved = 1 ORDER BY m.preferred DESC, a.id LIMIT 1""",
            row,
        ).lastrowid
        con.execute(
            """UPDATE aliases SET person_id = ? WHERE id IN
               (SELECT alias_id FROM person_merges WHERE merge_id = ? AND moved = 1)""",
            (person, *row),
        )
        con.execute("DELETE FROM person_merges WHERE merge_id >= ?", row)
