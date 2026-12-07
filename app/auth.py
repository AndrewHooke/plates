"""Аккаунты и вход: хэш паролей, сессионные cookie, ограничитель перебора, зависимости FastAPI."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time

from fastapi import HTTPException, Request, Response

from . import local

log = logging.getLogger("svetofor.auth")

COOKIE = "sv_session"
SESSION_DAYS = 30
PBKDF2_ITERATIONS = 200_000
MIN_PASSWORD = 6
USERNAME_MIN, USERNAME_MAX = 3, 32
ROLES = ("admin", "user")


# ---------- пароли ----------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(calc, bytes.fromhex(dk))
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))  # выравнивает время ответа для неизвестного логина


def validate_credentials(username: str, password: str | None, need_password: bool = True) -> str | None:
    """Возвращает текст ошибки или None. Логин 3..32, пароль >= 6."""
    if not USERNAME_MIN <= len(username) <= USERNAME_MAX:
        return f"Логин должен быть от {USERNAME_MIN} до {USERNAME_MAX} символов"
    if (need_password or password is not None) and (password is None or len(password) < MIN_PASSWORD):
        return f"Пароль должен быть не короче {MIN_PASSWORD} символов"
    return None


# ---------- сессии ----------
def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def login_user(response: Response, user_id: int) -> None:
    token = secrets.token_urlsafe(32)
    local.auth_session_create(_th(token), user_id, SESSION_DAYS)
    response.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", path="/")


def logout_user(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        local.auth_session_delete(_th(token))
    response.delete_cookie(COOKIE, path="/")


def current_user(request: Request) -> dict | None:
    token = request.cookies.get(COOKIE)
    return local.auth_session_user(_th(token)) if token else None


def require_user(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "Требуется вход")
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if user["role"] != "admin":
        raise HTTPException(403, "Только для администратора")
    return user


# ---------- ограничитель перебора пароля (в памяти процесса) ----------
LIMIT_ATTEMPTS = 10
LIMIT_WINDOW = 300.0
_fails: dict[tuple[str, str], list[float]] = {}
_fails_lock = threading.Lock()


def _recent(key, now: float) -> list[float]:
    lst = [t for t in _fails.get(key, []) if now - t < LIMIT_WINDOW]
    if lst:
        _fails[key] = lst
    else:
        _fails.pop(key, None)
    return lst


def rate_limited(ip: str, username: str) -> bool:
    with _fails_lock:
        return len(_recent((ip, username.lower()), time.monotonic())) >= LIMIT_ATTEMPTS


def register_failure(ip: str, username: str) -> None:
    with _fails_lock:
        key, now = (ip, username.lower()), time.monotonic()
        _recent(key, now)
        _fails.setdefault(key, []).append(now)


def reset_failures(ip: str, username: str) -> None:
    with _fails_lock:
        _fails.pop((ip, username.lower()), None)


def reset_limiter() -> None:
    with _fails_lock:
        _fails.clear()


# ---------- bootstrap из env ----------
def bootstrap_admin_from_env() -> bool:
    """Нет пользователей и заданы ADMIN_USER/ADMIN_PASSWORD -> создаёт администратора."""
    user, pwd = os.environ.get("ADMIN_USER", "").strip(), os.environ.get("ADMIN_PASSWORD", "")
    if not user or not pwd or local.users_count() > 0:
        return False
    err = validate_credentials(user, pwd)
    if err:
        log.error("ADMIN_USER/ADMIN_PASSWORD не подходят: %s", err)
        return False
    created = local.users_create(user, hash_password(pwd), "admin", only_if_empty=True)
    if created:
        log.info("auth: создан администратор «%s» из ADMIN_USER/ADMIN_PASSWORD", user)
    return bool(created)


def check_login(username: str, password: str) -> dict | None:
    """Пользователь (без хэша) при верной паре, иначе None; время ответа не зависит от наличия логина."""
    u = local.users_get_by_name(username)
    ok = verify_password(password, u["password_hash"] if u else _DUMMY_HASH)
    if not u or not ok:
        return None
    return {k: v for k, v in u.items() if k != "password_hash"}
