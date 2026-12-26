"""Real delete: remove a chat or a person and leave no copy in the file."""

import sqlite3

from tintrunk.errors import TinTrunkError


def find_chat(con: sqlite3.Connection, title: str, app: str = "") -> int:
    return _one(
        con.execute(
            "SELECT id, app FROM chats WHERE title = ? AND (? = '' OR app = ?)", (title, app, app)
        ).fetchall(),
        "chat",
    )


def find_person(con: sqlite3.Connection, name: str, app: str = "") -> int:
    return _one(
        con.execute(
            "SELECT person_id, app FROM aliases WHERE name = ? AND (? = '' OR app = ?)",
            (name, app, app),
        ).fetchall(),
        "person",
    )


def _one(rows: list[tuple[int, str]], what: str) -> int:
    ids = {row[0] for row in rows}
    if not ids:
        raise TinTrunkError(f"no {what} has exactly this name, see tintrunk list")
    if len(ids) > 1:
        apps = ", ".join(sorted(row[1] for row in rows))
        raise TinTrunkError(f"more than one {what} has this name, so add --app. Apps: {apps}")
    return ids.pop()


CHAT = "chat_id = ?"
PERSON = "alias_id IN (SELECT id FROM aliases WHERE person_id = ?)"


def count(con: sqlite3.Connection, where: str, id: int) -> int:
    return int(con.execute(f"SELECT count(*) FROM messages WHERE {where}", (id,)).fetchone()[0])


def forget(con: sqlite3.Connection, where: str, id: int) -> None:
    """Delete the messages and every name that nothing uses now. Then write the file again."""
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(f"DELETE FROM messages WHERE {where}", (id,))
        con.execute("DELETE FROM chats WHERE id NOT IN (SELECT chat_id FROM messages)")
        con.execute("DELETE FROM aliases WHERE id NOT IN (SELECT alias_id FROM messages)")
        con.execute("DELETE FROM people WHERE id NOT IN (SELECT person_id FROM aliases)")
        # A merged person can survive the deletion of the alias that supplied their name.
        con.execute(
            """UPDATE people SET name = (
                   SELECT min(name) FROM aliases WHERE person_id = people.id)
               WHERE NOT EXISTS (
                   SELECT 1 FROM aliases WHERE person_id = people.id AND name = people.name)"""
        )
        # The name of an export file often has the name of the chat in it.
        con.execute("DELETE FROM imports WHERE id NOT IN (SELECT import_id FROM messages)")
        for table in ("messages_fts", "keys_fts"):
            con.execute(f"INSERT INTO {table} ({table}) VALUES ('rebuild')")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("VACUUM")
