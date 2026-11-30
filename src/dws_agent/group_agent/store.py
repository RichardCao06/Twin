"""Persist reception, processing and the two outbound delivery attempts separately."""

from __future__ import annotations

import datetime as dt
import sqlite3
from contextlib import contextmanager

from dws_agent.core.crypto import decrypt_bytes, encrypt_bytes

from .ingress import Mention

_SCHEMA = """
CREATE TABLE IF NOT EXISTS group_agent_cursor (
    scope TEXT PRIMARY KEY, enabled_at TEXT NOT NULL, checkpoint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS group_agent_task (
    key TEXT PRIMARY KEY, scope TEXT NOT NULL, created_at TEXT NOT NULL,
    request BLOB, sensitive INTEGER NOT NULL, result BLOB,
    work TEXT NOT NULL DEFAULT 'queued',
    ack TEXT NOT NULL DEFAULT 'pending', ack_receipt TEXT,
    feedback TEXT NOT NULL DEFAULT 'pending', feedback_receipt TEXT
);
CREATE INDEX IF NOT EXISTS group_agent_scope ON group_agent_task(scope, created_at);
"""


class TaskStore:
    def __init__(self, conn: sqlite3.Connection, scope: str, key: bytes | None = None):
        self.conn, self.scope, self.key = conn, scope, key
        conn.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def window(self, now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
        self.conn.execute("INSERT OR IGNORE INTO group_agent_cursor VALUES (?, ?, ?)",
                          (self.scope, now.isoformat(), now.isoformat()))
        enabled, checkpoint = self.conn.execute(
            "SELECT enabled_at, checkpoint FROM group_agent_cursor WHERE scope=?", (self.scope,)
        ).fetchone()
        return dt.datetime.fromisoformat(enabled), dt.datetime.fromisoformat(checkpoint)

    def _seal(self, text: str) -> bytes:
        assert self.key is not None
        return encrypt_bytes(text.encode(), self.key)

    def open_text(self, ciphertext: bytes | None) -> str:
        assert self.key is not None
        return decrypt_bytes(ciphertext, self.key).decode() if ciphertext is not None else ""

    def receive(self, mentions: list[Mention], checkpoint: dt.datetime) -> int:
        added = 0
        with self._transaction():
            for mention in mentions:
                added += self.conn.execute(
                    "INSERT OR IGNORE INTO group_agent_task(key,scope,created_at,request,sensitive) "
                    "VALUES(?,?,?,?,?)",
                    (mention.key, self.scope, checkpoint.isoformat(),
                     None if mention.sensitive else self._seal(mention.request), mention.sensitive),
                ).rowcount
            self.conn.execute("UPDATE group_agent_cursor SET checkpoint=? WHERE scope=?",
                              (checkpoint.isoformat(), self.scope))
        return added

    def recover(self, interrupted: str) -> None:
        # A crash after a write could already have posted; retrying risks a duplicate.
        with self._transaction():
            for column in ("ack", "feedback"):
                self.conn.execute(f"UPDATE group_agent_task SET {column}='unknown' "
                                  f"WHERE scope=? AND {column}='sending'", (self.scope,))
            self.conn.execute("UPDATE group_agent_task SET work='failed',result=?,request=NULL "
                              "WHERE scope=? AND work='running'", (self._seal(interrupted), self.scope))

    def next_task(self):
        return self.conn.execute(
            "SELECT * FROM group_agent_task WHERE scope=? AND "
            "(ack='pending' OR work='queued' OR feedback='pending') ORDER BY created_at, rowid LIMIT 1",
            (self.scope,),
        ).fetchone()

    def begin_work(self, key: str) -> bool:
        return self.conn.execute("UPDATE group_agent_task SET work='running' "
                                 "WHERE scope=? AND key=? AND work='queued'", (self.scope, key)).rowcount == 1

    def finish_work(self, key: str, status: str, text: str) -> None:
        self.conn.execute("UPDATE group_agent_task SET work=?,result=?,request=NULL "
                          "WHERE scope=? AND key=? AND work='running'",
                          (status, self._seal(text), self.scope, key))

    def begin_send(self, key: str, phase: str) -> bool:
        if phase not in ("ack", "feedback"):
            raise ValueError("invalid delivery phase")
        return self.conn.execute(f"UPDATE group_agent_task SET {phase}='sending' "
                                 f"WHERE scope=? AND key=? AND {phase}='pending'",
                                 (self.scope, key)).rowcount == 1

    def finish_send(self, key: str, phase: str, status: str, receipt: str | None = None) -> None:
        if phase not in ("ack", "feedback"):
            raise ValueError("invalid delivery phase")
        self.conn.execute(f"UPDATE group_agent_task SET {phase}=?,{phase}_receipt=? "
                          f"WHERE scope=? AND key=? AND {phase}='sending'",
                          (status, receipt, self.scope, key))

    def status(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            "SELECT substr(key,1,12) AS task, created_at, work, ack, feedback FROM group_agent_task "
            "ORDER BY created_at DESC, rowid DESC LIMIT 30"
        )]
