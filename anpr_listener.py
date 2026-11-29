#!/usr/bin/env python3
"""Real-time ANPR (распознавание номеров) с камеры iFLOW F-EC-1A4-E через ISAPI alertStream.

Только стандартная библиотека Python 3.8+. ПК сам открывает соединение с камерой
(GET /ISAPI/Event/notification/alertStream, digest-авторизация) и получает события
в реальном времени. Переподключается сам, если соединение оборвалось.

Использование как модуль в другом проекте:

    from anpr_listener import listen

    def on_plate(event):
        print(event["plate"], event["event_time"], event["direction"])

    listen(on_plate)            # блокирующий вызов, работает бесконечно

Или запуск напрямую (печатает номера и пишет картинки в папку ./anpr_events):

    CAMERA_HOST=192.168.1.3 CAMERA_USER=admin CAMERA_PASSWORD=... python3 anpr_listener.py

Каждое событие ANPR — dict:
    plate, original_plate, event_time, received_at, channel, device_id,
    direction, confidence, plate_color, plate_type, vehicle_type, country,
    stamp (метка для имён картинок), xml (полный XML события)

Картинки (если камера их присылает) сохраняются в SAVE_DIR с меткой времени события
в имени файла; связь с номером — по метке времени.
"""

import os
import re
import time
import urllib.request
from datetime import datetime

HOST = os.environ.get("CAMERA_HOST", "192.168.1.3")
USER = os.environ.get("CAMERA_USER", "admin")
PASSWORD = os.environ.get("CAMERA_PASSWORD", "")
SAVE_DIR = os.environ.get("ANPR_SAVE_DIR", os.path.join(os.getcwd(), "anpr_events"))
SAVE_PICTURES = os.environ.get("ANPR_SAVE_PICTURES", "0") == "1"  # по умолчанию картинки не сохраняем
URL = f"http://{HOST}/ISAPI/Event/notification/alertStream"


def _tag(xml, name):
    m = re.search(rf"<{name}[^>]*>\s*(.*?)\s*</{name}>", xml, re.S)
    return m.group(1).strip() if m else None


def _open_stream():
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, URL, USER, PASSWORD)
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
    return opener.open(URL, timeout=120)


def _read_line(stream):
    out = b""
    while True:
        c = stream.read(1)
        if not c:
            return None
        out += c
        if out.endswith(b"\r\n"):
            return out[:-2]


def _read_headers(stream):
    lines = []
    while True:
        ln = _read_line(stream)
        if ln is None or ln == b"":
            break
        lines.append(ln.decode("latin-1"))
    return lines


def _save_picture(body, ctype, stamp, idx):
    os.makedirs(SAVE_DIR, exist_ok=True)
    ext = "jpg" if ("jpeg" in ctype or "jpg" in ctype) else "bin"
    path = os.path.join(SAVE_DIR, f"{stamp}_{idx}.{ext}")
    with open(path, "wb") as f:
        f.write(body)
    return path


def _stream_once(on_event):
    resp = _open_stream()
    ctype = resp.headers.get("Content-Type", "")
    bm = re.search(r'boundary="?([^";]+)"?', ctype)
    if not bm:
        raise RuntimeError(f"no multipart boundary in Content-Type: {ctype!r}")
    boundary = ("--" + bm.group(1)).encode()

    last_stamp = None   # метка времени последнего ANPR, по ней называем его картинки
    pic_idx = 0
    while True:
        line = _read_line(resp)
        if line is None:
            break
        if not line.startswith(boundary):
            continue
        headers = {}
        for h in _read_headers(resp):
            if ":" in h:
                k, v = h.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        length = int(headers.get("content-length", "0") or 0)
        body = b""
        while len(body) < length:
            chunk = resp.read(length - len(body))
            if not chunk:
                break
            body += chunk

        now = datetime.now()
        stamp = now.strftime("%Y%m%d_%H%M%S_%f")
        part_ctype = headers.get("content-type", "").lower()

        if "xml" in part_ctype or body.lstrip()[:1] == b"<":
            xml = body.decode("utf-8", errors="replace")
            if _tag(xml, "eventType") != "ANPR":
                continue  # служебные события (diskerror и т.п.) пропускаем
            last_stamp = stamp
            pic_idx = 0
            event = {
                "plate": _tag(xml, "licensePlate"),
                "original_plate": _tag(xml, "originalLicensePlate"),
                "event_time": _tag(xml, "dateTime"),
                "received_at": now.isoformat(timespec="seconds"),
                "channel": _tag(xml, "channelID"),
                "device_id": _tag(xml, "deviceID"),
                "direction": _tag(xml, "direction"),
                "confidence": _tag(xml, "confidenceLevel"),
                "plate_color": _tag(xml, "plateColor"),
                "plate_type": _tag(xml, "plateType"),
                "vehicle_type": _tag(xml, "vehicleType"),
                "country": _tag(xml, "country"),
                "stamp": stamp,  # по нему называются картинки: <stamp>_<n>.jpg
                "xml": xml,
            }
            on_event(event)
            continue

        # бинарная часть (картинка) — сохраняем рядом с последним ANPR-событием
        if SAVE_PICTURES and last_stamp is not None and body:
            _save_picture(body, part_ctype, last_stamp, pic_idx)
            pic_idx += 1


def listen(on_event, retry_delay=3):
    """Слушает камеру и вызывает on_event(dict) для каждого номера. Бесконечный цикл."""
    while True:
        try:
            _stream_once(on_event)
        except Exception as e:
            print(f"[{datetime.now():%H:%M:%S}] stream error: {e!r}", flush=True)
        time.sleep(retry_delay)


if __name__ == "__main__":
    if not PASSWORD:
        raise SystemExit("Задайте CAMERA_PASSWORD")

    def _print(ev):
        print(f"[{ev['event_time']}] {ev['plate']} dir={ev['direction']} "
              f"conf={ev['confidence']}", flush=True)

    listen(_print)
