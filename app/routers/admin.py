"""Админ-раздел: камеры и пользователи (только роль admin)."""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import auth, db, local, notify
from .. import cameras as cameras_cfg

router = APIRouter(prefix="/api/admin", dependencies=[Depends(auth.require_admin)])


# ---------- камеры ----------
def _pub(d: dict) -> dict:
    return {"id": d["id"], "name": d["name"], "type": d["type"], "host": d["host"], "port": d["port"],
            "user": d["user"], "has_password": bool(d["password"]), "ff_camera_id": d["ff_camera_id"],
            "enabled": d["enabled"]}


class CameraIn(BaseModel):
    name: Optional[str] = None
    type: Literal["iflow", "findface", "dahua"]
    enabled: bool = True
    host: Optional[str] = None
    port: Optional[int] = None
    user: Optional[str] = None
    password: Optional[str] = None
    ff_camera_id: Optional[int] = None


class CameraPut(BaseModel):
    name: Optional[str] = None
    type: Optional[Literal["iflow", "findface", "dahua"]] = None
    enabled: Optional[bool] = None
    host: Optional[str] = None
    port: Optional[int] = None
    user: Optional[str] = None
    password: Optional[str] = None
    ff_camera_id: Optional[int] = None


def _finish(d: dict, creating: bool) -> dict:
    """Нормализует и проверяет итоговое состояние камеры (422 при ошибке)."""
    d["name"] = (d.get("name") or "").strip()
    d["host"] = (d.get("host") or "").strip()
    if not d["name"]:
        raise HTTPException(422, "Укажите название камеры")
    if not d["host"]:
        raise HTTPException(422, "Укажите адрес (host)")
    if d["port"] is None:
        d["port"] = 80
    if isinstance(d["port"], bool) or not 1 <= d["port"] <= 65535:
        raise HTTPException(422, "Порт должен быть числом от 1 до 65535")
    d["user"] = (d.get("user") or "").strip() or "admin"
    if d["type"] in ("iflow", "dahua"):
        d["ff_camera_id"] = None
        if creating and not d.get("password"):
            raise HTTPException(422, "Укажите пароль камеры")
    else:
        if not isinstance(d["ff_camera_id"], int) or d["ff_camera_id"] <= 0:
            raise HTTPException(422, "Укажите ID камеры на сервере FindFace (целое число больше 0)")
        d["password"] = ""
    return d


def _save(fn):
    try:
        res = fn()
    except local.Conflict as e:
        raise HTTPException(409, str(e)) from e
    cameras_cfg.reload()
    return res


@router.get("/cameras")
def cameras_list():
    return [_pub(d) for d in local.cameras_list()]


@router.post("/cameras")
def cameras_create(body: CameraIn):
    d = _finish({**body.model_dump(), "password": body.password or ""}, creating=True)
    # id = название (при совпадении с архивной камерой иного подключения — «Название #N»;
    # точно та же удалённая камера возвращает свой прежний id), дальше неизменяем
    try:
        ev_ids = db.event_camera_ids()
    except db.DBUnavailable:
        ev_ids = set()
    return _pub(_save(lambda: local.cameras_create(d, ev_ids)))


@router.put("/cameras/{camera_id}")
def cameras_update(camera_id: str, body: CameraPut):
    cur = local.cameras_get(camera_id)
    if cur is None:
        raise HTTPException(404, "Камера не найдена")
    if body.type is not None and body.type != cur["type"]:
        raise HTTPException(422, "Тип камеры изменить нельзя")
    patch = {k: v for k, v in body.model_dump().items() if v is not None and k != "type"}
    if not patch.get("password"):
        patch.pop("password", None)  # пустой пароль = оставить прежний
    d = _finish({**cur, **patch}, creating=False)
    res = _save(lambda: local.cameras_update(camera_id, d))
    return _pub(res)


@router.delete("/cameras/{camera_id}")
def cameras_delete(camera_id: str):
    if not _save(lambda: local.cameras_delete(camera_id)):
        raise HTTPException(404, "Камера не найдена")
    return {"deleted": True}


# ---------- пользователи ----------
class UserIn(BaseModel):
    username: str
    password: str
    role: Literal["admin", "user"] = "user"
    email: Optional[str] = None


class UserPut(BaseModel):
    password: Optional[str] = None
    role: Optional[Literal["admin", "user"]] = None
    email: Optional[str] = None


def _email_or_422(value: str) -> str:
    """Нормализованный адрес; пустая строка допустима (очистка), иначе проверка формата."""
    email = (value or "").strip()
    if email:
        err = notify.validate_email(email)
        if err:
            raise HTTPException(422, err)
    return email


@router.get("/users")
def users_list():
    return local.users_list()


@router.post("/users")
def users_create(body: UserIn):
    username = body.username.strip()
    err = auth.validate_credentials(username, body.password)
    if err:
        raise HTTPException(422, err)
    email = _email_or_422(body.email or "")
    return _save_user(lambda: local.users_create(username, auth.hash_password(body.password), body.role,
                                                email=email or None))


def _save_user(fn):
    try:
        return fn()
    except local.Conflict as e:
        raise HTTPException(409, str(e)) from e


@router.put("/users/{user_id}")
def users_update(user_id: int, body: UserPut):
    if body.password:
        err = auth.validate_credentials("xxx", body.password)
        if err:
            raise HTTPException(422, err)
    email = local.UNSET if body.email is None else _email_or_422(body.email)
    res = _save_user(lambda: local.users_update(
        user_id, auth.hash_password(body.password) if body.password else None, body.role, email=email))
    if res is None:
        raise HTTPException(404, "Пользователь не найден")
    return res


@router.delete("/users/{user_id}")
def users_delete(user_id: int, me: dict = Depends(auth.require_admin)):
    if user_id == me["id"]:
        raise HTTPException(409, "Нельзя удалить самого себя")
    if not _save_user(lambda: local.users_delete(user_id)):
        raise HTTPException(404, "Пользователь не найден")
    return {"deleted": True}
