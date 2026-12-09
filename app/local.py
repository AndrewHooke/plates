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
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('admin','user')), created_at TEXT NOT NULL,
  email TEXT);
CREATE TABLE IF NOT EXISTS notify_prefs(
  user_id INTEGER NOT NULL, kind TEXT NOT NULL, camera_id TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(user_id, kind, camera_id));
CREATE TABLE IF NOT EXISTS auth_sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_auth_sessions_user ON auth_sessions(user_id);
CREATE TABLE IF NOT EXISTS cameras(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'iflow', host TEXT NOT NULL,
  port INTEGER NOT NULL DEFAULT 80, user TEXT NOT NULL DEFAULT 'admin', password TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1, ff_camera_id INTEGER, created_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cameras_ff ON cameras(host, ff_camera_id) WHERE type='findface';
CREATE TABLE IF NOT EXISTS camera_history(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, host TEXT NOT NULL, port INTEGER,
  ff_camera_id INTEGER, deleted_at TEXT NOT NULL);
"""


class Conflict(Exception):
    """Нарушение уникальности / бизнес-правила (роутер превращает в HTTP 409)."""


@contextmanager
def conn():
    path = get_settings().local_db_path
    with _lock:
        if path not in _inited:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(path)
            c.executescript(SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
            if "email" not in cols:  # БД создана прежней версией — добавляем колонку почты
                c.execute("ALTER TABLE users ADD COLUMN email TEXT")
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


# ---------- meta ----------
def meta_get(key: str) -> str | None:
    with conn() as c:
        r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def meta_set(key: str, value: str) -> None:
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))


# ---------- камеры (настройка хранится в БД приложения) ----------
_CAM_COLS = ("id", "name", "type", "host", "port", "user", "password", "enabled", "ff_camera_id")


def _cam_row(r) -> dict:
    d = {k: r[k] for k in _CAM_COLS}
    d["enabled"] = bool(d["enabled"])
    return d


def cameras_list() -> list[dict]:
    with conn() as c:
        return [_cam_row(r) for r in c.execute("SELECT * FROM cameras ORDER BY rowid")]


def cameras_get(camera_id: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    return _cam_row(r) if r else None


def _cam_check_unique(c, d: dict, exclude_id: str | None = None) -> None:
    for r in c.execute("SELECT id, name, host, ff_camera_id, type FROM cameras"):
        if r["id"] == exclude_id:
            continue
        if r["name"] == d["name"] or (exclude_id is None and r["id"] == d["name"]):
            raise Conflict("Камера с таким названием уже существует")
        if d["type"] == "findface" and r["type"] == "findface" and \
                r["host"] == d["host"] and r["ff_camera_id"] == d["ff_camera_id"]:
            raise Conflict("Камера FindFace с таким сервером и номером уже добавлена")


def camera_history_list() -> list[dict]:
    """Снимки удалённых камер (без пароля)."""
    with conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM camera_history")]


def _same_connection(a: dict, b: dict) -> bool:
    """Идентичность камеры: (название, тип, host, ff_camera_id)."""
    return (a["name"], a["type"], a["host"], a["ff_camera_id"]) == (b["name"], b["type"], b["host"], b["ff_camera_id"])


def cameras_create(d: dict, event_camera_ids: set[str] | frozenset[str] = frozenset()) -> dict:
    """Создаёт камеру; d["id"] выбирается здесь. Точно та же камера, что была удалена (по снимку) —
    прежний id (история возвращается из архива). Иначе id = название, а при конфликте с активной камерой,
    снимком или camera_id в БД событий (event_camera_ids — id без снимка) — «Название #2», #3…"""
    with conn() as c:
        _cam_check_unique(c, d)
        snaps = [dict(r) for r in c.execute("SELECT * FROM camera_history")]
        same = next((s for s in snaps if _same_connection(s, d)), None)
        if same:
            d["id"] = same["id"]
            c.execute("DELETE FROM camera_history WHERE id=?", (same["id"],))
        else:
            busy = {r[0] for r in c.execute("SELECT id FROM cameras")} | {s["id"] for s in snaps} \
                | set(event_camera_ids)
            cid, n = d["name"], 1
            while cid in busy:
                n += 1
                cid = f"{d['name']} #{n}"
            d["id"] = cid
        c.execute("INSERT INTO cameras VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (d["id"], d["name"], d["type"], d["host"], d["port"], d["user"], d["password"],
                   int(d["enabled"]), d["ff_camera_id"], now_s()))
    return d


def cameras_update(camera_id: str, d: dict) -> dict | None:
    """Обновляет все поля, кроме id и type. None — камеры нет."""
    with conn() as c:
        if not c.execute("SELECT 1 FROM cameras WHERE id=?", (camera_id,)).fetchone():
            return None
        _cam_check_unique(c, d, exclude_id=camera_id)
        c.execute("UPDATE cameras SET name=?, host=?, port=?, user=?, password=?, enabled=?, ff_camera_id=? "
                  "WHERE id=?", (d["name"], d["host"], d["port"], d["user"], d["password"],
                                 int(d["enabled"]), d["ff_camera_id"], camera_id))
    return cameras_get(camera_id)


def cameras_delete(camera_id: str) -> bool:
    """Удаляет камеру, сохраняя снимок подключения (без пароля), и убирает её из активной сессии;
    в журнале ролей камера помечается 'N' (старые записи остаются за своей группой)."""
    with conn() as c:
        r = c.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
        if not r:
            return False
        c.execute("INSERT OR REPLACE INTO camera_history VALUES (?,?,?,?,?,?,?)",
                  (r["id"], r["name"], r["type"], r["host"], r["port"], r["ff_camera_id"], now_s()))
        c.execute("DELETE FROM cameras WHERE id=?", (camera_id,))
        s = c.execute("SELECT * FROM session WHERE id=1").fetchone()
        if s:
            a = [x for x in json.loads(s["cameras_a"]) if x != camera_id]
            b = [x for x in json.loads(s["cameras_b"]) if x != camera_id]
            if not a and not b:
                c.execute("DELETE FROM session")
            else:
                c.execute("UPDATE session SET cameras_a=?, cameras_b=? WHERE id=1",
                          (json.dumps(a), json.dumps(b)))
        last = c.execute("SELECT role FROM role_log WHERE camera_id=? ORDER BY since DESC LIMIT 1",
                         (camera_id,)).fetchone()
        if last and last["role"] != "N":
            c.execute("INSERT OR REPLACE INTO role_log VALUES (?,?,?)",
                      (camera_id, "N", datetime.now().strftime(_FMT + ".%f")))
    return True


def cameras_seed(rows: list[dict]) -> None:
    """Разовый импорт камер из cameras.json и выставление флага cameras_seeded (одной транзакцией)."""
    with conn() as c:
        if c.execute("SELECT 1 FROM meta WHERE key='cameras_seeded'").fetchone():
            return
        ts = now_s()
        for d in rows:
            c.execute("INSERT OR IGNORE INTO cameras VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (d["id"], d["name"], d["type"], d["host"], d["port"], d["user"], d["password"],
                       int(d["enabled"]), d["ff_camera_id"], ts))
        c.execute("INSERT OR REPLACE INTO meta VALUES ('cameras_seeded','1')")


# ---------- пользователи и сессии входа ----------
UNSET = object()  # параметр не передан (email может быть установлен в None/"")


def _user(r) -> dict:
    return {"id": r["id"], "username": r["username"], "role": r["role"], "email": r["email"],
            "created_at": iso(r["created_at"])}


def users_count() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def users_list() -> list[dict]:
    with conn() as c:
        return [_user(r) for r in c.execute("SELECT * FROM users ORDER BY id")]


def users_get(user_id: int) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return _user(r) if r else None


def users_get_by_name(username: str) -> dict | None:
    """Со столбцом password_hash (только для проверки входа)."""
    with conn() as c:
        r = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    return {**_user(r), "password_hash": r["password_hash"]} if r else None


def _norm_email(email: str | None) -> str | None:
    email = (email or "").strip()
    return email or None


def users_create(username: str, password_hash: str, role: str, only_if_empty: bool = False,
                 email: str | None = None) -> dict | None:
    """Conflict — логин занят. None — only_if_empty и пользователи уже есть."""
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if only_if_empty and c.execute("SELECT 1 FROM users").fetchone():
            return None
        try:
            cur = c.execute("INSERT INTO users(username,password_hash,role,created_at,email) VALUES (?,?,?,?,?)",
                            (username, password_hash, role, now_s(), _norm_email(email)))
        except sqlite3.IntegrityError:
            raise Conflict("Пользователь с таким логином уже существует") from None
        r = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return _user(r)


def _admins_left(c, exclude_id: int) -> int:
    return c.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND id<>?", (exclude_id,)).fetchone()[0]


def users_update(user_id: int, password_hash: str | None = None, role: str | None = None,
                 email=UNSET) -> dict | None:
    """email=UNSET — не трогать; None/"" — очистить; иначе записать."""
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        r = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not r:
            return None
        if role and role != "admin" and r["role"] == "admin" and _admins_left(c, user_id) == 0:
            raise Conflict("Нельзя понизить последнего администратора")
        if password_hash:
            c.execute("UPDATE users SET password_hash=? WHERE id=?", (password_hash, user_id))
            c.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
        if role:
            c.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
        if email is not UNSET:
            c.execute("UPDATE users SET email=? WHERE id=?", (_norm_email(email), user_id))
        r = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return _user(r)


def users_set_email(user_id: int, email: str | None) -> dict | None:
    """Устанавливает/очищает почту пользователя. None — пользователя нет."""
    return users_update(user_id, email=email)


def users_delete(user_id: int) -> bool:
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        r = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not r:
            return False
        if r["role"] == "admin" and _admins_left(c, user_id) == 0:
            raise Conflict("Нельзя удалить последнего администратора")
        c.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM notify_prefs WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM users WHERE id=?", (user_id,))
    return True


# ---------- уведомления на почту ----------
def notify_prefs_get(user_id: int) -> dict:
    """{"monitor": bool, "watch": {camera_id: {"in_list": bool, "out_list": bool}}}"""
    with conn() as c:
        rows = c.execute("SELECT kind, camera_id FROM notify_prefs WHERE user_id=?", (user_id,)).fetchall()
    monitor, watch = False, {}
    for r in rows:
        if r["kind"] == "monitor":
            monitor = True
        elif r["kind"] == "watch_in":
            watch.setdefault(r["camera_id"], {"in_list": False, "out_list": False})["in_list"] = True
        elif r["kind"] == "watch_out":
            watch.setdefault(r["camera_id"], {"in_list": False, "out_list": False})["out_list"] = True
    return {"monitor": monitor, "watch": watch}


def notify_prefs_set(user_id: int, monitor: bool, watch: dict) -> None:
    """Полная замена подписок пользователя (одной транзакцией)."""
    rows = []
    if monitor:
        rows.append((user_id, "monitor", ""))
    for camera_id, flags in (watch or {}).items():
        if flags.get("in_list"):
            rows.append((user_id, "watch_in", camera_id))
        if flags.get("out_list"):
            rows.append((user_id, "watch_out", camera_id))
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM notify_prefs WHERE user_id=?", (user_id,))
        c.executemany("INSERT INTO notify_prefs VALUES (?,?,?)", rows)


def notify_targets() -> list[dict]:
    """Пользователи с непустой почтой: [{"id","username","email","monitor","watch"}]."""
    with conn() as c:
        users = [dict(r) for r in c.execute(
            "SELECT id, username, email FROM users WHERE email IS NOT NULL AND trim(email) <> '' ORDER BY id")]
        if not users:
            return []
        ids = [u["id"] for u in users]
        marks = ",".join("?" * len(ids))
        rows = c.execute(f"SELECT user_id, kind, camera_id FROM notify_prefs WHERE user_id IN ({marks})",
                         ids).fetchall()
    by_user: dict[int, list] = {}
    for r in rows:
        by_user.setdefault(r["user_id"], []).append((r["kind"], r["camera_id"]))
    out = []
    for u in users:
        monitor, watch = False, {}
        for kind, camera_id in by_user.get(u["id"], []):
            if kind == "monitor":
                monitor = True
            elif kind == "watch_in":
                watch.setdefault(camera_id, {"in_list": False, "out_list": False})["in_list"] = True
            elif kind == "watch_out":
                watch.setdefault(camera_id, {"in_list": False, "out_list": False})["out_list"] = True
        out.append({"id": u["id"], "username": u["username"], "email": u["email"],
                    "monitor": monitor, "watch": watch})
    return out


def auth_session_create(token_hash: str, user_id: int, days: int) -> None:
    with conn() as c:
        c.execute("INSERT INTO auth_sessions VALUES (?,?,?,?)",
                  (token_hash, user_id, now_s(), (datetime.now() + timedelta(days=days)).strftime(_FMT)))


def auth_session_user(token_hash: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT u.* FROM auth_sessions s JOIN users u ON u.id=s.user_id "
                      "WHERE s.token_hash=? AND s.expires_at > ?", (token_hash, now_s())).fetchone()
    return _user(r) if r else None


def auth_session_delete(token_hash: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash,))


# ---------- очистка ----------
def cleanup() -> dict:
    border = (datetime.now() - timedelta(days=RETENTION_DAYS)).strftime(_FMT)
    with conn() as c:
        e = c.execute("DELETE FROM excluded WHERE excluded_at < ?", (border,)).rowcount
        j = c.execute("DELETE FROM journal WHERE created_at < ?", (border,)).rowcount
        c.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now_s(),))
    return {"excluded": e, "journal": j}
