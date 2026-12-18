"""Private inbox kept separate from the downloadable game database."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager

from .. import config
from . import public_access

FORM_NONCE = "contact_nonce"
MESSAGE_LIMIT = 320
REPLY_LIMIT = 80
CAPACITY = 100
DAY = 86400
RETENTION_DAYS = 30


def submission_limit():
    return public_access.AttemptLimiter(window=3600, per_network=2, total=10)


submissions = submission_limit()


def inbox_path():
    return config.DATA_DIR / "contact.sqlite3"


@contextmanager
def inbox():
    path = inbox_path()
    if not path.exists():
        path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete = ON")
        db.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL,
            body TEXT NOT NULL, reply_to TEXT NOT NULL
        )""")
        # This write also serialises the capacity check and insert across processes.
        db.execute("DELETE FROM messages WHERE created <= ?", (time.time() - RETENTION_DAYS * DAY,))
        yield db


def save(body: str, reply_to: str) -> bool:
    with inbox() as db:
        if db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] >= CAPACITY:
            return False
        db.execute("INSERT INTO messages(created, body, reply_to) VALUES (?, ?, ?)",
                   (time.time(), body, reply_to))
        return True


def messages():
    with inbox() as db:
        return db.execute("""SELECT id, datetime(created, 'unixepoch') AS sent_at, body, reply_to
                             FROM messages ORDER BY id DESC""").fetchall()


def remove(message_id: int) -> None:
    with inbox() as db:
        db.execute("DELETE FROM messages WHERE id = ?", (message_id,))
