"""Режим «Списки камер»: для каждой камеры свой список номеров; события камеры делятся на
«номер из списка» и «номера нет в списке». Не зависит от сессии и ролей А/Б."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .. import cameras as cameras_cfg
from .. import auth, db, local
from ..config import EXPIRY_DAYS
from ..plates import normalize_plate
from ..service import photo_url

router = APIRouter(prefix="/api/watch", dependencies=[Depends(auth.require_user)])

MAX_PLATES = 5000


def _known(camera_id: str) -> dict:
    """Камера активная (есть в настройке камер) или архивная (события есть в БД)."""
    for c in cameras_cfg.configured():
        if c.id == camera_id:
            return {**c.public(), "archived": False}
    for c in db.archived_cameras():
        if c["id"] == camera_id:
            return {**c, "archived": True}
    raise HTTPException(404, "Камера не найдена")


@router.get("/cameras")
def watch_cameras():
    counts = local.cam_list_counts()
    stats = {c["id"]: c for c in db.list_cameras(36500)}
    active = [{**c, "list_count": counts.get(c["id"], 0)} for c in stats.values()]
    archived = [{**c, "list_count": counts.get(c["id"], 0)} for c in db.archived_cameras()]
    return {"active": active, "archived": archived}


@router.get("/{camera_id}/list")
def get_list(camera_id: str):
    _known(camera_id)
    return {"camera_id": camera_id, "plates": local.cam_list(camera_id)}


class ListIn(BaseModel):
    plates: list[str] = Field(max_length=MAX_PLATES)


@router.put("/{camera_id}/list")
def put_list(camera_id: str, body: ListIn):
    _known(camera_id)
    plates = list(dict.fromkeys(p for p in (normalize_plate(x) for x in body.plates) if p))
    if any(len(p) > 32 for p in plates):
        raise HTTPException(422, "Слишком длинный номер (максимум 32 символа)")
    local.cam_list_set(camera_id, plates)
    return {"camera_id": camera_id, "plates": sorted(plates)}


@router.get("/{camera_id}/events")
def camera_events(camera_id: str, limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    """Страница событий камеры (новые сверху) с признаком in_list; окно — EXPIRY_DAYS."""
    _known(camera_id)
    listed = set(local.cam_list(camera_id))
    events = db.fetch_events([camera_id], datetime.now() - timedelta(days=EXPIRY_DAYS),
                             strict=True, limit=limit, offset=offset, archived=True)
    items = []
    for e in events:
        plate = normalize_plate(e["plate"])
        items.append({"id": e["id"], "plate": plate or e["plate"],
                      "time": e["event_time"].strftime("%Y-%m-%dT%H:%M:%S") if e["event_time"] else None,
                      "in_list": plate in listed, "photo_url": photo_url(e)})
    return {"camera_id": camera_id, "items": items, "has_more": len(events) >= limit}
