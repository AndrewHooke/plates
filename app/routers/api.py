"""Все эндпоинты /api по контракту docs/CONTRACT.md."""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field, field_validator

from .. import cameras as cameras_cfg
from .. import auth, db, local, notify, photos, service
from ..config import (EXPIRY_DAYS, 
                      MAX_LOOKBACK_MINUTES, get_settings)
from ..plates import check_plate, normalize_plate

router = APIRouter(prefix="/api", dependencies=[Depends(auth.require_user)])
public_router = APIRouter(prefix="/api")  # без входа: /api/health


# ---------- служебное ----------
@router.get("/config")
def config():
    s = get_settings()
    return {"poll_interval_seconds": s.poll_interval_seconds, "max_lookback_minutes": MAX_LOOKBACK_MINUTES,
            "fuzzy_threshold": s.fuzzy_threshold, "history_limit": s.history_limit,
            "expiry_days": EXPIRY_DAYS,
            "cameras_configured": len(cameras_cfg.configured()),
            "findface_webhook_port": int(os.environ.get("FINDFACE_WEBHOOK_PORT") or 8189),
            "smtp_configured": notify.smtp_settings() is not None,
            "notify_poll_seconds": notify.poll_seconds()}


@public_router.get("/health")
def health():
    try:
        db.ping()
        return {"ok": True, "db": True}
    except db.DBUnavailable:
        return {"ok": False, "db": False}


@router.get("/cameras")
def cameras(days: int = Query(30, ge=1, le=3650)):
    return db.list_cameras(days)


# ---------- сессия ----------
class SessionIn(BaseModel):
    cameras_a: list[str] = []
    cameras_b: list[str] = []
    lookback_minutes: int = Field(ge=1, le=MAX_LOOKBACK_MINUTES)

    @field_validator("cameras_a", "cameras_b")
    @classmethod
    def _dedup(cls, v):
        return list(dict.fromkeys(x for x in v if x))


@router.post("/session")
def create_session(body: SessionIn):
    if not body.cameras_a and not body.cameras_b:
        raise HTTPException(422, "Назначьте хотя бы одну камеру в зону А или Б")
    if set(body.cameras_a) & set(body.cameras_b):
        raise HTTPException(422, "Камеры А и Б не должны пересекаться")
    known = set(cameras_cfg.configured_ids())
    unknown = [c for c in body.cameras_a + body.cameras_b if c not in known]
    if unknown:
        raise HTTPException(422, "Неизвестные камеры (нет в настройке камер): " + ", ".join(unknown))
    sid = local.create_session(body.cameras_a, body.cameras_b, body.lookback_minutes)
    return {"session_id": sid, "status": "active"}


@router.get("/session/current")
def current_session():
    s = local.get_session()
    if not s:
        raise HTTPException(404, "Сессия не найдена")
    return s


@router.delete("/session")
def stop_session():
    local.delete_session()
    return {"status": "stopped"}


# ---------- чёрный список ----------
class PlateIn(BaseModel):
    plate: str = Field(min_length=1, max_length=32)


@router.get("/blacklist")
def blacklist():
    session = service.require_session()
    excluded = local.excluded_set()
    now = datetime.now()
    items = service.load_blacklist(session, excluded).values()
    return [{"plate": e["plate"], "camera_id": e["camera_id"],
             "event_time": e["event_time"].strftime("%Y-%m-%dT%H:%M:%S"),
             "photo_url": service.photo_url(e), "event_id": e["id"],
             "days_remaining": service.days_remaining(e["event_time"], now)} for e in items]


@router.post("/blacklist/exclude")
def exclude(body: PlateIn):
    plate = normalize_plate(body.plate)
    if not plate:
        raise HTTPException(422, "Пустой номер")
    entry = None
    session = local.get_session()
    if session:
        entry = service.load_blacklist(session, set()).get(plate)
    ts = local.exclude(plate, entry and entry["camera_id"], entry and entry["event_time"],
                       entry and entry["id"])
    return {"plate": plate, "excluded_at": local.iso(ts)}


@router.delete("/blacklist/exclude/{plate}")
def restore(plate: str):
    p = normalize_plate(plate)
    if not local.restore(p):
        raise HTTPException(404, "Номер не найден среди исключённых")
    return {"plate": p, "restored": True}


@router.get("/blacklist/excluded")
def excluded():
    return local.list_excluded()


# ---------- события ----------
@router.get("/events/history")
def history(limit: int = Query(20, ge=1, le=200), offset: int = Query(0, ge=0)):
    """Страница истории камер Б (новые сверху) за окно хранения EXPIRY_DAYS."""
    session = service.require_session()
    events = db.fetch_events([], datetime.now() - timedelta(days=EXPIRY_DAYS), strict=True,
                             limit=limit, offset=offset, intervals=local.role_intervals("B"))
    return service.check_events(events, session)


@router.get("/events/latest")
def latest(since: datetime):
    session = service.require_session()
    since = max(since.replace(tzinfo=None), datetime.now() - timedelta(days=EXPIRY_DAYS))
    events = db.fetch_events([], since, limit=get_settings().history_limit,
                             intervals=local.role_intervals("B"))
    return service.check_events(events, session)


@router.get("/events")
def journal(camera_id: Optional[str] = None):
    known = set(cameras_cfg.configured_ids())
    if camera_id and camera_id not in known:
        return []
    return [e for e in local.journal_list(camera_id, get_settings().history_limit)
            if e["camera_id"] is None or e["camera_id"] in known]


class ResolveIn(BaseModel):
    verdict: str = Field(pattern="^(green|red)$")


@router.patch("/events/{event_id}/resolve")
def resolve(event_id: int, body: ResolveIn, x_operator: Optional[str] = Header(None)):
    if local.journal_get(event_id) is None:
        raise HTTPException(404, "Событие не найдено")
    ev = local.journal_resolve(event_id, body.verdict, x_operator or "operator")
    if ev is None:
        raise HTTPException(409, "Подтверждать можно только жёлтые события")
    return ev


class CheckIn(BaseModel):
    plate: str = Field(min_length=1, max_length=32)
    source_camera: Optional[str] = None


@router.post("/check")
def check(body: CheckIn):
    session = service.require_session()
    plate = normalize_plate(body.plate)
    if not plate:
        raise HTTPException(422, "Пустой номер")
    excluded = local.excluded_set()
    bl = service.load_blacklist(session, excluded)
    res = check_plate(plate, bl, excluded, None, get_settings().fuzzy_threshold)
    m = res["match"]
    local.journal_add(plate, body.source_camera, datetime.now(), res["status"], m, None, manual=True)
    photo_urls = []
    if m and bl.get(m["matched_plate"]):
        u = service.photo_url(bl[m["matched_plate"]])
        photo_urls = [u] if u else []
    return {"status": res["status"], "plate": plate,
            "matched_plate": m and m["matched_plate"], "matched_camera": m and m["matched_camera"],
            "matched_time": m and m["matched_time"], "similarity": m["similarity"] if m else None,
            "candidates": m["candidates"] if m else [], "photo_urls": photo_urls}


# ---------- фото ----------
def _event_or_404(event_id: str) -> dict:
    ev = db.get_event(event_id)
    if ev is None:
        raise HTTPException(404, "Событие не найдено")
    return ev  # фото архивных камер тоже доступны


@router.get("/photo/{event_id}")
def photo(event_id: str):
    ev = _event_or_404(event_id)
    d = photos.describe(ev["id"], ev["photo"])
    if d is None:
        raise HTTPException(404, "Фото отсутствует")
    return d


@router.get("/photo/{event_id}/image")
def photo_image(event_id: str, n: int = Query(0, ge=0, le=20)):
    ev = _event_or_404(event_id)
    res = photos.read_image(ev["photo"], n)
    if res is None:
        raise HTTPException(404, "Фото не найдено")
    if isinstance(res, str):
        return RedirectResponse(res)
    return Response(content=res[0], media_type=res[1])
