"""Аккаунты: состояние, первичная настройка, вход, выход (без требования входа)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from .. import auth, local

router = APIRouter(prefix="/api/auth")


class Credentials(BaseModel):
    username: str
    password: str


def _pub(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "role": u["role"]}


@router.get("/state")
def state(request: Request):
    user = auth.current_user(request)
    return {"setup_required": local.users_count() == 0, "user": _pub(user) if user else None}


@router.post("/setup")
def setup(body: Credentials, response: Response):
    username = body.username.strip()
    err = auth.validate_credentials(username, body.password)
    if err:
        raise HTTPException(422, err)
    try:
        user = local.users_create(username, auth.hash_password(body.password), "admin", only_if_empty=True)
    except local.Conflict as e:
        raise HTTPException(409, str(e)) from e
    if user is None:
        raise HTTPException(409, "Администратор уже создан")
    auth.login_user(response, user["id"])
    return _pub(user)


@router.post("/login")
def login(body: Credentials, request: Request, response: Response):
    username = body.username.strip()
    ip = request.client.host if request.client else "?"
    if auth.rate_limited(ip, username):
        raise HTTPException(429, "Слишком много попыток входа, попробуйте через 5 минут")
    user = auth.check_login(username, body.password)
    if user is None:
        auth.register_failure(ip, username)
        raise HTTPException(401, "Неверный логин или пароль")
    auth.reset_failures(ip, username)
    auth.login_user(response, user["id"])
    return _pub(user)


@router.post("/logout")
def logout(request: Request, response: Response):
    auth.logout_user(request, response)
    return {"ok": True}
