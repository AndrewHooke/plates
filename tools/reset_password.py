#!/usr/bin/env python
"""Восстановление доступа: создать пользователя или сменить ему пароль.

    python tools/reset_password.py <логин> [--admin]

Новый пароль спрашивается через getpass. --admin делает пользователя администратором
(для нового пользователя роль по умолчанию — user). Сессии входа пользователя сбрасываются.
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import auth, local  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Создать пользователя / сменить пароль")
    ap.add_argument("username")
    ap.add_argument("--admin", action="store_true", help="сделать администратором")
    a = ap.parse_args()
    username = a.username.strip()
    pwd = getpass.getpass("Новый пароль: ")
    if pwd != getpass.getpass("Повторите пароль: "):
        print("Пароли не совпадают", file=sys.stderr)
        return 1
    err = auth.validate_credentials(username, pwd)
    if err:
        print(err, file=sys.stderr)
        return 1
    h = auth.hash_password(pwd)
    existing = local.users_get_by_name(username)
    try:
        if existing:
            local.users_update(existing["id"], h, "admin" if a.admin else None)
            print(f"Пароль пользователя «{existing['username']}» изменён"
                  + (", роль: admin" if a.admin else ""))
        else:
            local.users_create(username, h, "admin" if a.admin else "user")
            print(f"Создан пользователь «{username}» (роль: {'admin' if a.admin else 'user'})")
    except local.Conflict as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
