#!/usr/bin/env python3
"""Приём распознанных номеров с камер DAHUA (сервер сам подключается к камере).

Только стандартная библиотека Python 3.8+.

Как работает: скрипт открывает к камере HTTP-соединение

    GET /cgi-bin/eventManager.cgi?action=attach&codes=[...]

с digest-авторизацией и держит его открытым. Камера ничего не инициирует,
поэтому белый IP нужен только камере, серверу он не нужен.

Запуск на всю смену (всё пишется в файлы, терминал не нужен):

    DAHUA_PASSWORD='...' nohup python3 dahua_listener.py > /dev/null 2>&1 &

Быстрая проверка связи на 20 секунд (в данные ничего не пишет):

    DAHUA_PASSWORD='...' python3 dahua_listener.py --probe

Файлы в выводе (по умолчанию data/dahua, задаётся DAHUA_OUT_DIR):

    listener.log     журнал работы: подключения, разрывы, номера
    raw/<дата>.log   сырой поток камеры байт в байт — видно, присылала ли
                     камера что-то вообще и в каком виде
    events.jsonl     все события, которые камера отдала
    plates.jsonl     только события, где нашёлся номер

Если проезд был, а в plates.jsonl его нет — открывайте raw/<дата>.log:
камера либо ничего не прислала (тогда вопрос к подписке или настройкам
камеры), либо прислала в другом формате (тогда правится разбор ниже).
"""

import argparse
import json
import logging
import os
import re
import signal
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOST = os.environ.get("DAHUA_HOST", "31.173.97.42")
PORT = os.environ.get("DAHUA_PORT", "8081")
USER = os.environ.get("DAHUA_USER", "admin")
PASSWORD = os.environ.get("DAHUA_PASSWORD", "")

# По умолчанию подписываемся на все коды: так в raw-лог попадёт всё, что
# камера готова отдать, и будет видно, есть ли вообще события.
CODES = os.environ.get("DAHUA_CODES", "All")

OUT_DIR = os.environ.get("DAHUA_OUT_DIR", "data/dahua")
READ_TIMEOUT = int(os.environ.get("DAHUA_READ_TIMEOUT", "90"))
RECONNECT_DELAY = int(os.environ.get("DAHUA_RECONNECT_DELAY", "10"))
MAX_CONN_AGE = int(os.environ.get("DAHUA_MAX_CONN_AGE", "0"))  # 0 = не ограничивать
RAW_MAX_MB = int(os.environ.get("DAHUA_RAW_MAX_MB", "200"))

# Code=TrafficJunction;action=Pulse;index=0;data={...}
CODE_RE = re.compile(
    r"^Code=(?P<code>[^;]*);action=(?P<action>[^;]*);index=(?P<index>\d+);data=(?P<data>.*)$"
)

log = logging.getLogger("dahua")

_stop = False


def _handle_signal(signum, _frame):
    global _stop
    _stop = True
    log.info("получен сигнал %s, останавливаюсь", signum)


# ---------------------------------------------------------------- утилиты


def _brace_delta(line):
    """Сколько скобок { } добавила строка, игнорируя скобки внутри строк JSON."""
    depth = 0
    in_str = False
    esc = False
    for ch in line:
        if esc:
            esc = False
            continue
        if ch == "\\" and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
    return depth


def _extract_plate(obj):
    """Достаёт номер из события. Возвращает (номер, откуда взяли) либо ("", None)."""
    o = obj.get("Object")
    if isinstance(o, dict) and o.get("ObjectType") == "Plate" and o.get("Text"):
        return str(o["Text"]).strip(), "Object.Text"

    tc = obj.get("TrafficCar")
    if isinstance(tc, dict) and tc.get("PlateNumber"):
        return str(tc["PlateNumber"]).strip(), "TrafficCar.PlateNumber"

    # запасные пути — на случай, если прошивка отдаёт номер в другом месте
    for path in (
        ("PlateResult", "PlateNumber"),
        ("Plate", "Text"),
        ("Result", "PlateNumber"),
        ("CarPlate", "Text"),
    ):
        cur = obj
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                cur = None
                break
        if isinstance(cur, str) and cur.strip():
            return cur.strip(), ".".join(path)

    return "", None


def _event_time(utc, utc_ms):
    """UTC-секунды и миллисекунды с камеры -> локальное время человека."""
    if not isinstance(utc, (int, float)) or utc <= 0:
        return None
    try:
        return datetime.fromtimestamp(utc, tz=timezone.utc).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _append_jsonl(path, record):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _rotate_raw(path):
    """Сырой лог не должен разрастись неограниченно за полсуток."""
    try:
        if os.path.exists(path) and os.path.getsize(path) > RAW_MAX_MB * 1024 * 1024:
            os.replace(path, path + ".1")
    except OSError as e:
        log.warning("не получилось повернуть %s: %s", path, e)


# ---------------------------------------------------------------- приём потока


def _open_stream(url, read_timeout):
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, url, USER, PASSWORD)
    opener = urllib.request.build_opener(
        urllib.request.HTTPDigestAuthHandler(mgr),
        urllib.request.HTTPBasicAuthHandler(mgr),
    )
    req = urllib.request.Request(url, headers={"Connection": "keep-alive"})
    return opener.open(req, timeout=read_timeout)


def _stream_once(url, raw_path, counters, read_timeout):
    """Одно соединение: читаем строки, пока камера их шлёт. Вернулись — переподключимся."""
    log.info("подключаюсь к %s", url)
    resp = _open_stream(url, read_timeout)
    started = time.time()
    ctype = resp.headers.get("Content-Type", "")
    log.info(
        "соединение установлено: HTTP %s, Content-Type: %s",
        getattr(resp, "status", "?"),
        ctype or "(неизвестен)",
    )

    raw = open(raw_path, "ab")
    try:
        collecting = False
        brace = 0
        json_lines = []
        cur_meta = None

        while not _stop:
            if MAX_CONN_AGE and time.time() - started > MAX_CONN_AGE:
                log.info("переподключаюсь по таймеру (соединение старше %d с)", MAX_CONN_AGE)
                break

            try:
                raw_line = resp.readline()
            except socket.timeout:
                # Тишина дольше READ_TIMEOUT. Для NAT это нормально: переподключаемся,
                # заодно получаем признак, что процесс жив.
                log.info(
                    "нет данных %d с, переподключаюсь (событий принято: %d, номеров: %d)",
                    read_timeout,
                    counters["events"],
                    counters["plates"],
                )
                break

            if not raw_line:
                log.info("камера закрыла соединение")
                break

            raw.write(raw_line)
            if counters["bytes"] % (1024 * 1024) < len(raw_line):
                _rotate_raw(raw_path)
            counters["bytes"] += len(raw_line)

            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")

            # продолжаем собирать многострочный JSON
            if collecting:
                json_lines.append(line)
                brace += _brace_delta(line)
                if brace <= 0:
                    collecting = False
                    _handle_json("\n".join(json_lines), cur_meta, raw_path, counters)
                    json_lines = []
                    brace = 0
                    cur_meta = None
                continue

            m = CODE_RE.match(line)
            if m:
                cur_meta = {
                    "code": m.group("code"),
                    "action": m.group("action"),
                    "index": int(m.group("index")),
                }
                first = m.group("data")
                json_lines = [first]
                brace = _brace_delta(first)
                collecting = brace > 0
                if not collecting:
                    _handle_json(first, cur_meta, raw_path, counters)
                    cur_meta = None
                continue

            # всё остальное (heartbeats, границы multipart) — только в raw-лог
            if line.startswith("Code="):
                log.debug("служебное событие: %s", line[:200])

    finally:
        try:
            raw.close()
        except OSError:
            pass
        try:
            resp.close()
        except Exception:
            pass


def _handle_json(text, meta, raw_path, counters):
    meta = meta or {}
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        log.warning(
            "не разобрался как JSON (code=%s): %s",
            meta.get("code"),
            text[:300].replace("\n", " "),
        )
        return

    if not isinstance(obj, dict):
        return

    counters["events"] += 1
    plate, source = _extract_plate(obj)
    utc = obj.get("UTC")
    utc_ms = obj.get("UTCMS")

    record = {
        "received_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "code": meta.get("code"),
        "action": meta.get("action"),
        "index": meta.get("index"),
        "plate": plate or None,
        "plate_source": source,
        "event_time": _event_time(utc, utc_ms),
        "utc": utc,
        "utc_ms": utc_ms,
    }

    try:
        _append_jsonl(os.path.join(OUT_DIR, "events.jsonl"), record)
    except OSError as e:
        log.error("не записал событие: %s", e)

    if plate:
        counters["plates"] += 1
        log.info(
            "НОМЕР %s  (событие камеры: %s, получено: %s)",
            plate,
            record["event_time"] or "без времени",
            record["received_at"],
        )
        try:
            _append_jsonl(os.path.join(OUT_DIR, "plates.jsonl"), record)
        except OSError as e:
            log.error("не записал номер: %s", e)
    else:
        log.info(
            "событие без номера (code=%s action=%s): %s",
            meta.get("code"),
            meta.get("action"),
            json.dumps(obj, ensure_ascii=False)[:300],
        )


# ---------------------------------------------------------------- запуск


def _setup_logging(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    log.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    fh = logging.FileHandler(os.path.join(out_dir, "listener.log"), encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    sh.setLevel(logging.INFO)
    log.addHandler(sh)


def main():
    global OUT_DIR

    ap = argparse.ArgumentParser(description="Приём номеров с камер DAHUA")
    ap.add_argument("--probe", action="store_true",
                    help="привязаться на 20 секунд и показать, что приходит (в данные не пишет)")
    ap.add_argument("--duration", type=int, default=0,
                    help="работать N секунд и выйти (0 — бесконечно)")
    ap.add_argument("--codes", default=CODES, help="список кодов событий, через запятую")
    ap.add_argument("--out", default=OUT_DIR, help="каталог для логов и данных")
    args = ap.parse_args()

    OUT_DIR = args.out
    codes = args.codes

    if not PASSWORD:
        sys.exit("Задайте переменную окружения DAHUA_PASSWORD")

    _setup_logging(OUT_DIR)
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    url = "http://{}:{}/cgi-bin/eventManager.cgi?action=attach&codes={}".format(
        HOST, PORT, urllib.parse.quote("[{}]".format(codes))
    )
    raw_name = datetime.now().strftime("%Y-%m-%d") + ".log"
    raw_path = os.path.join(OUT_DIR, "raw", raw_name)
    os.makedirs(os.path.dirname(raw_path), exist_ok=True)

    probe_deadline = time.time() + 20 if args.probe else 0
    deadline = time.time() + args.duration if args.duration else 0

    counters = {"bytes": 0, "events": 0, "plates": 0}
    backoff = RECONNECT_DELAY
    # в режиме probe короткий таймаут, чтобы проверять дедлайн, а не висеть на readline
    read_timeout = 5 if args.probe else READ_TIMEOUT

    log.info(
        "старт: камера %s:%s, коды [%s], вывод %s%s",
        HOST, PORT, codes, OUT_DIR,
        " (режим probe, 20 секунд)" if args.probe else "",
    )

    while not _stop:
        if probe_deadline and time.time() > probe_deadline:
            log.info("probe завершён")
            break
        if deadline and time.time() > deadline:
            break
        try:
            _stream_once(url, raw_path, counters, read_timeout)
            backoff = RECONNECT_DELAY
        except urllib.error.HTTPError as e:
            if e.code == 401:
                log.error("камера ответила 401 — неверный логин или пароль")
                break
            log.error("HTTP %s: %s", e.code, e.reason)
        except urllib.error.URLError as e:
            log.error("камера недоступна: %s", e.reason)
        except OSError as e:
            log.error("ошибка сети: %s", e)
        except Exception as e:  # не даём падению убить полсуточной смены
            log.exception("непредвиденная ошибка: %r", e)

        if _stop:
            break
        time.sleep(backoff)
        backoff = min(backoff * 2, 120)

    log.info(
        "итог: байт принято %d, событий %d, номеров %d",
        counters["bytes"], counters["events"], counters["plates"],
    )


if __name__ == "__main__":
    main()