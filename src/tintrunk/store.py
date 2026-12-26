"""The database: one SQLite file in a folder that only the user can read."""

import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from tintrunk.errors import TinTrunkError

FILE = "trunk.db"
# Marks (M*) are a part of the word. Without them, SQLite cuts Hindi and Kannada words into pieces.
TOKENS = "tokenize=\"unicode61 remove_diacritics 2 categories 'L* N* Co Mn Mc'\""

# One entry for each version of the tables. Never change an old entry. Add a new one.
MIGRATIONS = [
    f"""
    CREATE TABLE imports (
        id INTEGER PRIMARY KEY, file TEXT NOT NULL, sha256 TEXT, app TEXT NOT NULL,
        imported_at INTEGER NOT NULL, messages INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
    CREATE TABLE aliases (
        id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL REFERENCES people(id),
        app TEXT NOT NULL, name TEXT NOT NULL, UNIQUE (app, name));
    CREATE TABLE chats (
        id INTEGER PRIMARY KEY, app TEXT NOT NULL, title TEXT NOT NULL, UNIQUE (app, title));
    CREATE TABLE messages (
        id INTEGER PRIMARY KEY, import_id INTEGER NOT NULL REFERENCES imports(id),
        chat_id INTEGER NOT NULL REFERENCES chats(id),
        alias_id INTEGER NOT NULL REFERENCES aliases(id),
        sent_at INTEGER NOT NULL, -- milliseconds since 1970 in UTC
        body TEXT NOT NULL, search_key TEXT NOT NULL,
        source_id TEXT, reply_to TEXT, attachment TEXT,
        fingerprint BLOB NOT NULL UNIQUE);
    CREATE INDEX messages_by_chat ON messages (chat_id, sent_at, id);
    CREATE VIRTUAL TABLE messages_fts USING fts5(
        body, content='messages', content_rowid='id', {TOKENS});
    CREATE VIRTUAL TABLE keys_fts USING fts5(
        search_key, content='messages', content_rowid='id', {TOKENS});
    """,
    """
    CREATE TABLE person_merges (
        merge_id INTEGER NOT NULL,
        alias_id INTEGER NOT NULL REFERENCES aliases(id) ON DELETE CASCADE,
        moved INTEGER NOT NULL,
        preferred INTEGER NOT NULL,
        PRIMARY KEY (merge_id, alias_id));
    CREATE INDEX merges_by_alias ON person_merges (alias_id);
    CREATE INDEX aliases_by_person ON aliases (person_id, name);
    """,
]


def default_home() -> Path:
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"], "TinTrunk")
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share", "tintrunk")


def connect(home: Path) -> sqlite3.Connection:
    """Open the database and create or update its tables."""
    file = home / FILE
    if not file.exists():
        _make_private(home)
    con = sqlite3.connect(file, timeout=30, isolation_level=None)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA secure_delete = ON")
    con.execute("PRAGMA cache_size = -32000")
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        con.close()
        raise TinTrunkError("a newer version of Tin Trunk made this database, so update Tin Trunk")
    for number, script in enumerate(MIGRATIONS[version:], version + 1):
        con.executescript(f"BEGIN; {script} PRAGMA user_version = {number}; COMMIT;")
    return con


def _make_private(home: Path) -> None:
    """Lock the folder, so the database and its temporary files are private from the start."""
    if home.exists() and any(home.iterdir()):
        raise TinTrunkError(f"{home} has other files in it, so choose a new or empty folder")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform == "win32":
        system = Path(os.environ["SYSTEMROOT"], "System32")
        # The account number (SID), because Windows can print the letters of a name wrong.
        user = subprocess.run([system / "whoami.exe", "/user", "/nh"], capture_output=True)
        sid = re.search(rb"S-1-[\d-]+", user.stdout)
        if not sid:
            raise TinTrunkError("Windows does not say which account this is")
        grant = f"*{sid[0].decode()}:(OI)(CI)F"
        # The folder can have entries for other accounts, so /reset removes them first.
        for change in (["/reset"], ["/inheritance:r", "/grant:r", grant]):
            command = [str(system / "icacls.exe"), str(home), *change]
            if subprocess.run(command, capture_output=True).returncode:
                raise TinTrunkError(f"Windows could not make the folder {home} private")
    else:
        home.chmod(0o700)
        os.close(os.open(home / FILE, os.O_CREAT | os.O_EXCL, 0o600))
