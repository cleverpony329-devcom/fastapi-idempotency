"""Keeps the first response for each key in SQLite."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Saved:
    fingerprint: str
    status: int | None  # None while the first request is still running
    headers: list[tuple[str, str]]
    body: bytes


class SQLiteStore:
    """Works across processes on one machine that share the file."""

    def __init__(
        self,
        path: Path | str,
        *,
        keep_seconds: float = 86_400,
        lock_seconds: float = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._keep, self._lock_for, self._clock = keep_seconds, lock_seconds, clock
        self._mutex = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.execute(
            "create table if not exists idempotency (key text primary key, fingerprint text,"
            " token text, status int, headers text, body blob, expires real)"
        )

    def begin(self, key: str, fingerprint: str, token: str) -> Saved | None:
        """Reserve the key and return None, or return what is already stored."""
        now = self._clock()
        with self._mutex:
            self._db.execute("delete from idempotency where expires <= ?", (now,))
            added = self._db.execute(
                "insert into idempotency values (?, ?, ?, null, '[]', x'', ?)"
                " on conflict do nothing",
                (key, fingerprint, token, now + self._lock_for),
            )
            if added.rowcount:
                return None
            row = self._db.execute(
                "select fingerprint, status, headers, body from idempotency where key = ?", (key,)
            ).fetchone()
        if row is None:  # released by another process just now; let the client retry
            return Saved(fingerprint, None, [], b"")
        return Saved(row[0], row[1], [tuple(pair) for pair in json.loads(row[2])], row[3])

    def finish(
        self, key: str, token: str, status: int, headers: list[tuple[str, str]], body: bytes
    ) -> None:
        with self._mutex:
            self._db.execute(
                "update idempotency set status = ?, headers = ?, body = ?, expires = ?"
                " where key = ? and token = ?",
                (status, json.dumps(headers), body, self._clock() + self._keep, key, token),
            )

    def release(self, key: str, token: str) -> None:
        with self._mutex:
            self._db.execute("delete from idempotency where key = ? and token = ?", (key, token))
