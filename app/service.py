"""Бизнес-логика: чёрный список, проверка событий, журнал."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException

from . import db, local
from .config import EXPIRY_DAYS, MAX_LOOKBACK_MINUTES, get_settings
from .photos import image_url, kind
from .plates import check_plate, normalize_confidence, normalize_plate


def require_session() -> dict:
    s = local.get_session()
    if not s or not s["active"]:
        raise HTTPException(409, "Нет активной сессии")
    return s


def blacklist_since(session: dict, now: datetime | None = None) -> datetime:
    """Оба ограничения одновременно: lookback оператора и потолок 20 дней."""
    now = now or datetime.now()
    minutes = min(int(session["lookback_minutes"]), MAX_LOOKBACK_MINUTES)
    return max(now - timedelta(minutes=minutes), now - timedelta(days=EXPIRY_DAYS))


def blacklist_cameras(session: dict) -> list[str]:
    """Камеры А сессии; если зона А пуста — камеры, ранее назначавшиеся в зону А (старые события)."""
    return session["cameras_a"] or local.known_a_cameras()


def load_blacklist(session: dict, excluded: set[str]) -> dict:
    """{нормализованный номер: самая свежая запись}, без исключённых."""
    events = db.fetch_events(blacklist_cameras(session), blacklist_since(session), strict=True)
    index: dict = {}
    for e in events:  # новые сверху
        p = normalize_plate(e["plate"])
        if p and p not in excluded and p not in index and e["event_time"]:
            index[p] = {**e, "plate": p, "event_id": e["id"]}
    return index


def days_remaining(event_time: datetime, now: datetime | None = None) -> int:
    return max(0, EXPIRY_DAYS - ((now or datetime.now()) - event_time).days)


def photo_url(entry: dict) -> str | None:
    return image_url(entry["id"], 0) if kind(entry.get("photo")) else None


def check_events(events: list[dict], session: dict) -> list[dict]:
    """Проверяет события камер Б, пишет в журнал (идемпотентно), возвращает объекты событий."""
    if not events:
        return []
    excluded = local.excluded_set()
    existing = local.journal_by_sources([e["id"] for e in events])
    blacklist = None
    out = []
    thr = get_settings().fuzzy_threshold
    for e in events:
        key = str(e["id"])
        if key in existing:
            out.append(existing[key])
            continue
        if blacklist is None:
            blacklist = load_blacklist(session, excluded)
        conf = normalize_confidence(e["confidence"])
        plate = normalize_plate(e["plate"])
        res = check_plate(plate, blacklist, excluded, conf, thr)
        out.append(local.journal_add(plate, e["camera_id"], e["event_time"], res["status"],
                                     res["match"], conf, source_event_id=e["id"]))
    return out
