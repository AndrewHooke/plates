#!/usr/bin/env python3
"""Проверка настроек SMTP по шагам: DNS, порт, приветствие, шифрование, вход, отправка.

Берёт те же переменные, что и приложение (SMTP_* из окружения или .env), и печатает результат каждого шага
вместе с ответом сервера — так видно, что именно ломается.

    set -a; . ./.env; set +a
    .venv/bin/python tools/check_smtp.py                 # письмо на SMTP_FROM (или SMTP_USER)
    .venv/bin/python tools/check_smtp.py --to me@ex.ru   # на конкретный адрес
"""
from __future__ import annotations

import argparse
import socket
import ssl
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import notify  # noqa: E402  (после правки sys.path: скрипт запускают из любого каталога)


def _detail(e: BaseException) -> str:
    text = f"{e.__class__.__name__}: {e}"
    reply = notify._server_reply(e)
    return text + (f" | сервер ответил: {reply}" if reply else "")


def step(name: str, fn):
    """Выполняет шаг, печатает «ok/FAIL» и время; при ошибке — None."""
    t0 = time.time()
    try:
        res = fn()
        print(f"  [ok   {time.time() - t0:5.1f}с] {name}" + (f": {res}" if res else ""))
        return res
    except Exception as e:  # noqa: BLE001 — диагностика: показываем любую ошибку
        print(f"  [FAIL {time.time() - t0:5.1f}с] {name}: {_detail(e)}")
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to", help="адрес получателя тестового письма (по умолчанию SMTP_FROM)")
    ap.add_argument("--no-send", action="store_true", help="только проверить связь и вход, письмо не отправлять")
    a = ap.parse_args(argv)

    s = notify.smtp_settings()
    if s is None:
        print("SMTP не настроен: переменная SMTP_HOST пуста — рассылка выключена.")
        print("Задайте SMTP_* в .env и повторите (см. README, раздел «Уведомления на почту»).")
        return 2
    to = (a.to or s["sender"]).strip()
    print(f"host={s['host']} port={s['port']} security={s['security']} "
          f"user={s['user'] or '(без входа)'} from={s['sender']} to={to}"
          + (" insecure(tls без проверки сертификата)" if s["insecure"] else ""))

    print("1. DNS и порты")
    ip = step(f"имя {s['host']} разбирается", lambda: socket.gethostbyname(s["host"]))
    if not ip:
        return 1
    open_ports = []
    for p in dict.fromkeys([s["port"], 465, 587, 25]):
        sock = socket.socket()
        sock.settimeout(4)
        try:
            sock.connect((s["host"], p))
            open_ports.append(p)
            print(f"  [ok   ] порт {p} открыт")
        except OSError as e:
            print(f"  [     ] порт {p} недоступен: {e.__class__.__name__} {e}")
        finally:
            sock.close()
    if s["port"] not in open_ports:
        print(f"\nПорт {s['port']} закрыт или недоступен. Открытые порты: {open_ports or 'нет'}. "
              "Проверьте SMTP_PORT и фаервол.")
        return 1

    print("2. Подключение и шифрование")
    ctx = notify._tls_context(s["insecure"]) if s["security"] != "none" else None
    client = step("подключение", lambda: smtplib_connect(s, ctx))
    if client is None:
        return 1
    try:
        step("приветствие EHLO", lambda: ", ".join(sorted(client.esmtp_features)) or "сервер без расширений")
        if s["security"] == "starttls":
            step("STARTTLS", lambda: client.starttls(context=ctx) and "шифрование включено")
            step("EHLO после TLS", lambda: len(client.esmtp_features) and "ok")
        if s["user"]:
            print("3. Вход")
            step(f"вход пользователя {s['user']}", lambda: client.login(s["user"], s["password"]))
        else:
            print("3. Вход: не нужен (SMTP_USER пуст)")
        if a.no_send:
            print("\nСвязь и вход в порядке (письмо не отправлялось: --no-send).")
            return 0
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001
            pass

    print("4. Отправка письма (тем же кодом, что и приложение)")
    try:
        notify.send_email(to, "Светофор: проверка почты",
                          "Это письмо отправлено из «Светофора» для проверки настроек почты.")
    except notify.NotifyError as e:
        print(f"  [FAIL] {e}")
        print("\nПодсказки: 587 — обычно SMTP_SECURITY=starttls, 465 — ssl, 25 — none. "
              "Самоподписанный сертификат — SMTP_INSECURE=1.")
        return 1
    print("  [ok   ] письмо принято сервером")
    print("\nГотово. Если письмо не пришло — проверьте папку «Спам» и что адрес получателя существует.")
    return 0


def smtplib_connect(s: dict, ctx):
    """SMTP-клиент по настройкам (ssl — сразу шифрованный сокет, иначе обычный)."""
    import smtplib
    if s["security"] == "ssl":
        return smtplib.SMTP_SSL(s["host"], s["port"], timeout=s["timeout"], context=ctx)
    return smtplib.SMTP(s["host"], s["port"], timeout=s["timeout"])


if __name__ == "__main__":
    sys.exit(main())
