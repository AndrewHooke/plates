"""Локальная SQLite бэкенда: сессия, исключения, журнал проверок."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .config import RETENTION_DAYS, get_settings

_FMT = "%Y-%m-%d %H:%M:%S"
_lock = threading.Lock()
_inited: set[str] = set()

SCHEMA = """
CREATE TABLE IF NOT EXISTS session(
  id INTEGER PRIMARY KEY CHECK (id = 1), session_id TEXT NOT NULL, cameras_a TEXT NOT NULL,
  cameras_b TEXT NOT NULL, lookback_minutes INTEGER NOT NULL, history_days INTEGER NOT NULL,
  created_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS role_log(
  camera_id TEXT NOT NULL, role TEXT NOT NULL, since TEXT NOT NULL, PRIMARY KEY(camera_id, since));
CREATE TABLE IF NOT EXISTS cam_lists(
  camera_id TEXT NOT NULL, plate TEXT NOT NULL, added_at TEXT NOT NULL, PRIMARY KEY(camera_id, plate));
CREATE TABLE IF NOT EXISTS excluded(
  plate TEXT PRIMARY KEY, excluded_at TEXT NOT NULL, camera_id TEXT, event_time TEXT, event_id TEXT);
CREATE TABLE IF NOT EXISTS journal(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source_event_id TEXT UNIQUE, plate TEXT NOT NULL, camera_id TEXT,
  event_time TEXT, status TEXT NOT NULL, match TEXT, confidence REAL, manual INTEGER NOT NULL DEFAULT 0,
  reviewed_by TEXT, reviewed_at TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_journal_cam_time ON journal(camera_id, event_time);
CREATE INDEX IF NOT EXISTS ix_journal_created ON journal(created_at);
"""


@contextmanager
def conn():
    path = get_settings().local_db_path
    with _lock:
        if path not in _inited:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(path)
            c.executescript(SCHEMA)
            c.commit()
            c.close()
            _inited.add(path)
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


def init() -> None:
    with conn() as c:  # сессия есть, а журнала ролей нет (старая версия) — восстанавливаем из сессии
        r = c.execute("SELECT * FROM session WHERE id=1").fetchone()
        if r and not c.execute("SELECT 1 FROM role_log LIMIT 1").fetchone():
            _log_roles(c, json.loads(r["cameras_a"]), json.loads(r["cameras_b"]), r["created_at"])


def now_s() -> str:
    return datetime.now().strftime(_FMT)


def iso(s: str | None) -> str | None:
    return s.replace(" ", "T") if s else None


# ---------- сессия ----------
def _session_dict(r) -> dict:
    return {"session_id": r["session_id"], "cameras_a": json.loads(r["cameras_a"]),
            "cameras_b": json.loads(r["cameras_b"]), "lookback_minutes": r["lookback_minutes"],
            "created_at": iso(r["created_at"]),
            "active": bool(r["active"])}


def _log_roles(c, a, b, ts: str) -> None:
    """Фиксирует, к какой группе (A/B/N — вне групп) относится каждая камера начиная с момента ts."""
    last = {}
    for cam, role in c.execute("SELECT camera_id, role FROM role_log ORDER BY since"):
        last[cam] = role
    new = {**{cam: "N" for cam in last}, **{cam: "B" for cam in b}, **{cam: "A" for cam in a}}
    for cam, role in new.items():
        if last.get(cam) != role:
            c.execute("INSERT OR REPLACE INTO role_log VALUES (?,?,?)", (cam, role, ts))


def create_session(a, b, lookback) -> str:
    sid = str(uuid.uuid4())
    with conn() as c:
        c.execute("DELETE FROM session")
        c.execute("INSERT INTO session VALUES (1,?,?,?,?,0,?,1)",
                  (sid, json.dumps(a), json.dumps(b), lookback, now_s()))
        _log_roles(c, a, b, datetime.now().strftime(_FMT + ".%f"))  # микросекунды: смены в одну секунду не склеиваются
    return sid


def role_intervals(role: str) -> list[tuple[str, str | None, str | None]]:
    """Интервалы [start, end) времени события, когда камера состояла в группе `role`.

    Принадлежность записи группе фиксируется моментом распознавания: переезд камеры из А в Б
    не переносит старые записи. События раньше первой записи журнала относятся к первой группе камеры.
    """
    with conn() as c:
        rows = c.execute("SELECT camera_id, role, since FROM role_log ORDER BY camera_id, since").fetchall()
    out, by_cam = [], {}
    for r in rows:
        by_cam.setdefault(r["camera_id"], []).append((r["role"], r["since"]))
    for cam, entries in by_cam.items():
        for i, (rl, since) in enumerate(entries):
            if rl == role:
                out.append((cam, None if i == 0 else since,
                            entries[i + 1][1] if i + 1 < len(entries) else None))
    return out


def get_session() -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM session WHERE id=1").fetchone()
    return _session_dict(r) if r else None


def delete_session() -> None:
    with conn() as c:
        c.execute("DELETE FROM session")


# ---------- списки номеров камер (режим «Списки камер», не зависит от сессии) ----------
def cam_list(camera_id: str) -> list[str]:
    with conn() as c:
        return [r[0] for r in c.execute(
            "SELECT plate FROM cam_lists WHERE camera_id=? ORDER BY plate", (camera_id,))]


def cam_list_set(camera_id: str, plates: list[str]) -> None:
    ts = now_s()
    with conn() as c:
        c.execute("DELETE FROM cam_lists WHERE camera_id=?", (camera_id,))
        c.executemany("INSERT INTO cam_lists VALUES (?,?,?)", [(camera_id, p, ts) for p in plates])


def cam_list_counts() -> dict[str, int]:
    with conn() as c:
        return {r[0]: r[1] for r in c.execute("SELECT camera_id, COUNT(*) FROM cam_lists GROUP BY camera_id")}


# ---------- исключения ----------
def exclude(plate: str, camera_id=None, event_time=None, event_id=None) -> str:
    ts = now_s()
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO excluded VALUES (?,?,?,?,?)",
                  (plate, ts, camera_id, event_time.strftime(_FMT) if event_time else None,
                   None if event_id is None else str(event_id)))
    return ts


def restore(plate: str) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM excluded WHERE plate=?", (plate,)).rowcount > 0


def list_excluded() -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM excluded ORDER BY excluded_at DESC").fetchall()
    return [{"plate": r["plate"], "excluded_at": iso(r["excluded_at"]),
             "camera_id": r["camera_id"], "event_time": iso(r["event_time"])} for r in rows]


def excluded_set() -> set[str]:
    with conn() as c:
        return {r["plate"] for r in c.execute("SELECT plate FROM excluded")}


# ---------- журнал ----------
def event_dict(r) -> dict:
    status = r["status"]
    return {"id": r["id"], "source_event_id": r["source_event_id"], "plate": r["plate"],
            "camera_id": r["camera_id"], "time": iso(r["event_time"]), "status": status,
            "confidence": r["confidence"], "match": json.loads(r["match"]) if r["match"] else None,
            "manual": bool(r["manual"]), "reviewed_by": r["reviewed_by"],
            "reviewed_at": iso(r["reviewed_at"]), "resolved": r["reviewed_at"] is not None}


def journal_add(plate, camera_id, event_time, status, match, confidence,
                manual=False, source_event_id=None) -> dict:
    """Идемпотентно по source_event_id: существующая запись возвращается как есть."""
    sid = None if source_event_id is None else str(source_event_id)
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO journal(source_event_id,plate,camera_id,event_time,status,match,"
                  "confidence,manual,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (sid, plate, camera_id, event_time.strftime(_FMT) if event_time else None, status,
                   json.dumps(match, ensure_ascii=False) if match else None, confidence,
                   int(manual), now_s()))
        r = (c.execute("SELECT * FROM journal WHERE source_event_id=?", (sid,)).fetchone() if sid
             else c.execute("SELECT * FROM journal WHERE id=last_insert_rowid()").fetchone())
    return event_dict(r)


def journal_by_sources(ids: list) -> dict[str, dict]:
    out: dict[str, dict] = {}
    ids = [str(i) for i in ids]
    with conn() as c:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            for r in c.execute(f"SELECT * FROM journal WHERE source_event_id IN ({q})", chunk):
                out[r["source_event_id"]] = event_dict(r)
    return out


def journal_list(camera_id=None, limit=1000) -> list[dict]:
    sql, args = "SELECT * FROM journal", []
    if camera_id:
        sql += " WHERE camera_id=?"
        args.append(camera_id)
    sql += " ORDER BY event_time DESC, id DESC LIMIT ?"
    args.append(limit)
    with conn() as c:
        return [event_dict(r) for r in c.execute(sql, args)]


def journal_get(event_id: int) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM journal WHERE id=?", (event_id,)).fetchone()
    return event_dict(r) if r else None


def journal_resolve(event_id: int, verdict: str, reviewer: str) -> dict | None:
    """Атомарно: меняет только yellow. None — не yellow (или нет записи)."""
    with conn() as c:
        cur = c.execute("UPDATE journal SET status=?, reviewed_by=?, reviewed_at=? "
                        "WHERE id=? AND status='yellow'", (verdict, reviewer, now_s(), event_id))
        if cur.rowcount == 0:
            return None
        r = c.execute("SELECT * FROM journal WHERE id=?", (event_id,)).fetchone()
    return event_dict(r)


# ---------- очистка ----------
def cleanup() -> dict:
    border = (datetime.now() - timedelta(days=RETENTION_DAYS)).strftime(_FMT)
    with conn() as c:
        e = c.execute("DELETE FROM excluded WHERE excluded_at < ?", (border,)).rowcount
        j = c.execute("DELETE FROM journal WHERE created_at < ?", (border,)).rowcount
    return {"excluded": e, "journal": j}
