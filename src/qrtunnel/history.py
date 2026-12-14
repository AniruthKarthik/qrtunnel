"""Versioned, transactional local transfer history."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .utils import format_size

_FIELDS = ("timestamp", "direction", "filename", "size", "client_ip", "sha256")
_INSERT = "INSERT INTO transfers (timestamp, direction, filename, size, client_ip, sha256) VALUES (?, ?, ?, ?, ?, ?)"


class HistoryStore:
    def __init__(self, directory, retention=1000):
        self.directory = Path(directory)
        self.database = self.directory / "history.sqlite3"
        self.legacy = self.directory / "history.json"
        self.retention = retention

    @contextmanager
    def connection(self):
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.database.exists():
                os.close(os.open(self.database, os.O_CREAT | os.O_WRONLY, 0o600))
            with closing(sqlite3.connect(str(self.database), timeout=3)) as conn:
                conn.row_factory = sqlite3.Row
                if not conn.execute("PRAGMA user_version").fetchone()[0]:
                    self.migrate(conn)
                yield conn
        except sqlite3.Error as error:
            raise OSError(f"History unavailable: {error}") from error

    def migrate(self, conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0]:
                return
            conn.execute(
                """CREATE TABLE transfers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL, direction TEXT NOT NULL, filename TEXT NOT NULL,
                    size INTEGER NOT NULL, client_ip TEXT NOT NULL, sha256 TEXT
                )"""
            )
            try:
                with self.legacy.open(encoding="utf-8") as source:
                    rows = json.load(source)
            except FileNotFoundError:
                rows = []
            except (UnicodeError, ValueError):
                rows = []
            if isinstance(rows, list):
                conn.executemany(_INSERT, self.legacy_rows(rows))
            conn.execute("PRAGMA user_version = 1")

    def legacy_rows(self, rows):
        for row in rows[-self.retention :]:
            if not isinstance(row, dict) or not isinstance(row.get("filename"), str):
                continue
            size = row.get("size", 0)
            if not isinstance(size, int) or not 0 <= size <= 2**63 - 1:
                size = 0
            yield (
                str(row.get("timestamp", "")),
                str(row.get("direction", "")),
                row["filename"],
                size,
                str(row.get("client_ip", "")),
                row.get("sha256") if isinstance(row.get("sha256"), str) else None,
            )

    def page(self, limit=50, before=None):
        limit = max(1, min(limit, self.retention))
        if not self.database.exists() and not self.legacy.exists():
            return [], None
        where = "WHERE id < ?" if before is not None else ""
        params = (before, limit + 1) if before is not None else (limit + 1,)
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT id, {', '.join(_FIELDS)} FROM transfers {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        cursor = rows[limit - 1]["id"] if len(rows) > limit else None
        return [{field: row[field] for field in _FIELDS} for row in reversed(rows[:limit])], cursor

    def clear(self):
        with self.connection() as conn, conn:
            conn.execute("DELETE FROM transfers")

    def record(self, filename, size, client_ip, direction, sha256=None):
        timestamp = datetime.now(timezone.utc).isoformat()
        with self.connection() as conn, conn:
            conn.execute(_INSERT, (timestamp, direction, filename, size, client_ip, sha256))
            conn.execute(
                "DELETE FROM transfers WHERE id <= (SELECT id FROM transfers ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (self.retention,),
            )


def history_file():
    return Config.CONFIG_DIR / "history.sqlite3"


def load_history():
    store = HistoryStore(Config.CONFIG_DIR)
    return store.page(limit=store.retention)[0]


def clear_history():
    HistoryStore(Config.CONFIG_DIR).clear()


def log_transfer(filename, size, client_ip, direction, sha256=None):
    HistoryStore(Config.CONFIG_DIR).record(filename, size, client_ip, direction, sha256)


def print_history(limit=20):
    try:
        entries = HistoryStore(Config.CONFIG_DIR).page(limit=limit)[0] if limit > 0 else []
    except OSError as error:
        print(f"Could not read history: {error}")
        return
    if not entries:
        print("No transfer history found.")
        return

    for entry in entries:
        print(
            f"{entry['timestamp']}  {entry['direction']:7}  {format_size(entry['size']):>10}  "
            f"{entry['client_ip']:15}  {entry['filename']}"
        )
