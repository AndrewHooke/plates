"""Профиль текущего пользователя: почта и подписки на уведомления."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import auth, cameras as cameras_cfg, db, local, notify

router = APIRouter(prefix="/api/me", dependencies=[Depends(auth.require_user)])
log = logging.getLogger("svetofor.notify")


class EmailIn(BaseModel):
    email: str


class WatchIn(BaseModel):
    camera_id: str
    in_list: bool = False
    out_list: bool = False


class NotificationsIn(BaseModel):
    monitor: bool = False
    watch: list[WatchIn] = []


def _pub(user: dict) -> dict:
    return {"id": user["id"], "username": user["username"], "role": user["role"], "email": user["email"],
            "smtp_configured": notify.smtp_settings() is not None,
            "notifications": local.notify_prefs_get(user["id"])}


@router.get("")
def profile(me: dict = Depends(auth.require_user)):
    return _pub(me)


@router.put("")
def update_profile(body: EmailIn, me: dict = Depends(auth.require_user)):
    email = body.email.strip()
    if email:
        err = notify.validate_email(email)
        if err:
            raise HTTPException(422, err)
    user = local.users_set_email(me["id"], email)
    if user is None:
        raise HTTPException(404, "Пользователь не найден")
    return _pub(user)


@router.put("/notifications")
def update_notifications(body: NotificationsIn, me: dict = Depends(auth.require_user)):
    known = set(cameras_cfg.configured_ids())
    try:
        known |= {c["id"] for c in db.archived_cameras()}
    except db.DBUnavailable:  # БД событий недоступна — проверяем только активные камеры
        pass
    for item in body.watch:
        if item.camera_id not in known:
            raise HTTPException(422, f"Неизвестная камера: {item.camera_id}")
    watch = {w.camera_id: {"in_list": w.in_list, "out_list": w.out_list} for w in body.watch}
    local.notify_prefs_set(me["id"], body.monitor, watch)
    return local.notify_prefs_get(me["id"])


@router.post("/test-email")
def test_email(me: dict = Depends(auth.require_user)):
    email = (me["email"] or "").strip()
    if not email:
        raise HTTPException(422, "Укажите почту в профиле")
    if notify.smtp_settings() is None:
        raise HTTPException(409, "Отправка почты не настроена администратором")
    try:
        notify.send_email(email, "Светофор: проверка почты",
                          "Это письмо отправлено из «Светофора» для проверки настроек почты.")
    except notify.NotifyError as e:
        log.warning("notify: проверка почты не удалась: %s", e)
        raise HTTPException(502, str(e)) from e
    return {"sent": True}