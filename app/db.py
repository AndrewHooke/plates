"""READ-ONLY доступ к БД распознавания. Колонки берутся из маппинга в env."""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from urllib.parse import quote

from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from . import cameras as cameras_cfg
from . import schema
from .config import get_settings

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$.]*$")
_engines: dict[str, Engine] = {}


class DBUnavailable(Exception):
    """БД распознавания недоступна или неверно настроена (-> HTTP 503)."""


def _engine(url: str) -> Engine:
    eng = _engines.get(url)
    if eng is None:
        u = make_url(url)
        if u.get_backend_name() == "sqlite":
            path = u.database or ""
            uri = f"file:{quote(path)}?mode=ro"

            def creator():
                conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
                conn.execute("PRAGMA query_only=ON")
                return conn

            eng = create_engine("sqlite://", creator=creator, poolclass=NullPool)
        else:
            eng = create_engine(url, pool_pre_ping=True)
        _engines[url] = eng
    return eng


def is_sqlite() -> bool:
    return make_url(get_settings().db_url).get_backend_name() == "sqlite"


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise DBUnavailable(f"Недопустимое имя в маппинге колонок: {name!r}")
    return name


def _tparam(dt: datetime):
    return dt.strftime("%Y-%m-%d %H:%M:%S") if is_sqlite() else dt


def parse_time(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def init_events_db() -> bool:
    """Разовая инициализация собственной sqlite-БД событий (если файла нет). Не-sqlite не трогаем."""
    url = get_settings().db_url
    try:
        return schema.ensure_db_file(url)
    except (sqlite3.Error, OSError) as exc:
        raise DBUnavailable(f"БД распознавания недоступна: {exc.__class__.__name__}") from exc


def _run(sql, params: dict, expanding: list[str] | None = None):
    s = get_settings()
    init_events_db()  # файла нет -> создаём пустую схему; дальше доступ read-only
    stmt = text(sql)
    if expanding:
        stmt = stmt.bindparams(*[bindparam(n, expanding=True) for n in expanding])
    try:
        with _engine(s.db_url).connect() as conn:
            return conn.execute(stmt, params).mappings().all()
    except (SQLAlchemyError, sqlite3.Error, OSError) as exc:
        raise DBUnavailable(f"БД распознавания недоступна: {exc.__class__.__name__}") from exc


def _select_cols() -> str:
    s = get_settings()
    conf = f", {_ident(s.col_confidence)} AS confidence" if s.col_confidence else ", NULL AS confidence"
    return (f"{_ident(s.col_id)} AS id, {_ident(s.col_plate)} AS plate, {_ident(s.col_time)} AS event_time, "
            f"{_ident(s.col_camera)} AS camera_id, {_ident(s.col_photo)} AS photo{conf}")


def _row(r) -> dict:
    return {"id": r["id"], "plate": r["plate"] or "", "event_time": parse_time(r["event_time"]),
            "camera_id": None if r["camera_id"] is None else str(r["camera_id"]),
            "photo": r["photo"], "confidence": r["confidence"]}


def ping() -> bool:
    s = get_settings()
    _run(f"SELECT {_ident(s.col_id)} FROM {_ident(s.table)} LIMIT 1", {})
    return True


def list_cameras(days: int) -> list[dict]:
    """Только настроенные камеры; last_seen/events_count — из БД событий за `days`."""
    cams = cameras_cfg.configured()
    if not cams:
        return []
    s = get_settings()
    t, cam, tm = _ident(s.table), _ident(s.col_camera), _ident(s.col_time)
    rows = _run(
        f"SELECT {cam} AS id, MAX({tm}) AS last_seen, COUNT(*) AS cnt FROM {t} "
        f"WHERE {tm} >= :since AND {cam} IN :cams GROUP BY {cam}",
        {"since": _tparam(datetime.now() - timedelta(days=days)), "cams": [c.id for c in cams]}, ["cams"])
    stats = {str(r["id"]): (parse_time(r["last_seen"]), r["cnt"]) for r in rows}
    out = []
    for c in cams:
        ls, cnt = stats.get(c.id, (None, 0))
        out.append({**c.public(), "last_seen": ls.strftime("%Y-%m-%dT%H:%M:%S") if ls else None,
                    "events_count": cnt})
    return out


def event_camera_ids() -> set[str]:
    """Все camera_id, встречающиеся в БД событий."""
    s = get_settings()
    t, cam = _ident(s.table), _ident(s.col_camera)
    return {str(r["id"]) for r in _run(f"SELECT DISTINCT {cam} AS id FROM {t} WHERE {cam} IS NOT NULL", {})}


def archived_cameras() -> list[dict]:
    """Камеры, чьи события есть в БД, но которых нет среди настроенных (id = camera_id события).
    Подключение (name/type/host/ff_camera_id/deleted_at) — из снимка camera_history, если он есть;
    у камер без снимка (удалены до его появления) type/host/ff_camera_id = null, name = id."""
    from . import local
    s = get_settings()
    t, cam, tm = _ident(s.table), _ident(s.col_camera), _ident(s.col_time)
    rows = _run(f"SELECT {cam} AS id, MAX({tm}) AS last_seen, COUNT(*) AS cnt FROM {t} "
                f"WHERE {cam} IS NOT NULL GROUP BY {cam}", {})
    known = set(cameras_cfg.configured_ids())
    snaps = {h["id"]: h for h in local.camera_history_list()}
    out = []
    for r in rows:
        cid = str(r["id"])
        if cid in known:
            continue
        ls = parse_time(r["last_seen"])
        h = snaps.get(cid)
        out.append({"id": cid, "name": h["name"] if h else cid, "type": h["type"] if h else None,
                    "host": h["host"] if h else None, "ff_camera_id": h["ff_camera_id"] if h else None,
                    "last_seen": ls.strftime("%Y-%m-%dT%H:%M:%S") if ls else None,
                    "events_count": r["cnt"], "deleted_at": local.iso(h["deleted_at"]) if h else None})
    out.sort(key=lambda x: x["last_seen"] or "", reverse=True)
    return out


def fetch_events(cameras: list[str], since: datetime, *, strict: bool = False,
                 limit: int | None = None, offset: int = 0, archived: bool = False,
                 intervals: list | None = None) -> list[dict]:
    """События с event_time > since (strict) или >= since, новые сверху.

    cameras — события этих камер целиком; либо intervals=[(camera_id, start|None, end|None)] —
    события камеры только в [start, end) (принадлежность группе А/Б по моменту распознавания).
    Камеры вне cameras.json отбрасываются; archived=True отдаёт и их (архив).
    """
    s = get_settings()
    t, cam, tm = _ident(s.table), _ident(s.col_camera), _ident(s.col_time)
    allowed = set(cameras_cfg.configured_ids())
    params: dict = {"since": _tparam(since)}
    expanding = None
    if intervals is not None:
        parts = []
        for i, (cid, start, end) in enumerate(intervals):
            if not archived and cid not in allowed:
                continue
            p = f"({cam} = :c{i}"
            params[f"c{i}"] = cid
            if start:
                p += f" AND {tm} >= :s{i}"
                params[f"s{i}"] = start
            if end:
                p += f" AND {tm} < :e{i}"
                params[f"e{i}"] = end
            parts.append(p + ")")
        if not parts:
            return []
        who = "(" + " OR ".join(parts) + ")"
    else:
        if not archived:
            cameras = [c for c in cameras if c in allowed]
        if not cameras:
            return []
        who, params["cams"], expanding = f"{cam} IN :cams", list(cameras), ["cams"]
    op = ">" if strict else ">="
    sql = (f"SELECT {_select_cols()} FROM {t} WHERE {who} AND {tm} {op} :since "
           f"ORDER BY {tm} DESC, {_ident(s.col_id)} DESC")
    if limit:
        sql += " LIMIT :lim"
        params["lim"] = int(limit)
        if offset:
            sql += " OFFSET :off"
            params["off"] = int(offset)
    return [_row(r) for r in _run(sql, params, expanding)]


def max_event_id() -> int | None:
    """Наибольший числовой id события в БД (None — событий нет или id не число)."""
    s = get_settings()
    rows = _run(f"SELECT MAX({_ident(s.col_id)}) AS id FROM {_ident(s.table)}", {})
    v = rows[0]["id"] if rows else None
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def fetch_events_after(after_id: int, limit: int = 200) -> list[dict]:
    """События с id > after_id по возрастанию id (все камеры, включая архивные)."""
    s = get_settings()
    sql = (f"SELECT {_select_cols()} FROM {_ident(s.table)} WHERE {_ident(s.col_id)} > :after "
           f"ORDER BY {_ident(s.col_id)} ASC LIMIT :lim")
    return [_row(r) for r in _run(sql, {"after": after_id, "lim": int(limit)})]


def get_event(event_id) -> dict | None:
    s = get_settings()
    if isinstance(event_id, str) and event_id.lstrip("-").isdigit():
        event_id = int(event_id)
    rows = _run(f"SELECT {_select_cols()} FROM {_ident(s.table)} WHERE {_ident(s.col_id)} = :id",
                {"id": event_id})
    return _row(rows[0]) if rows else None
