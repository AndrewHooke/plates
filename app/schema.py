"""Схема БД событий распознавания (SQLite) — общая для ingest.py и бэкенда."""
from __future__ import annotations

import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plate TEXT,
    event_time TEXT,
    camera_id TEXT,
    photo TEXT,
    confidence REAL,
    direction TEXT,
    raw_plate TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_time ON events(event_time);
CREATE INDEX IF NOT EXISTS ix_events_cam_time ON events(camera_id, event_time);
"""


def sqlite_path(url: str) -> str:
    if not url.startswith("sqlite:///"):
        raise ValueError(f"ожидается sqlite:/// URL, получено: {url}")
    return url[len("sqlite:///"):]


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def ensure_db_file(url: str) -> bool:
    """Если БД — sqlite и файла нет: создаёт папку и пустую схему. Иначе ничего не делает.
    Возвращает True, если файл был создан. Ошибки ФС/SQLite пробрасываются (sqlite3.Error, OSError)."""
    if not url.startswith("sqlite:///"):
        return False
    path = sqlite_path(url)
    if not path or path == ":memory:" or os.path.exists(path):
        return False
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        init_schema(conn)
    finally:
        conn.close()
    return True
