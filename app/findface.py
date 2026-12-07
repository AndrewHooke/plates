"""Приём вебхуков FindFace Multi (только stdlib).

Сервер слушает POST по любому пути; тело — JSON-список событий или одиночный объект.
Событие принимается, только если по camera.screenshot (http://<host>/cameras/<id>/screenshot/)
находится включённая камера type='findface' с тем же host и ff_camera_id. Остальные молча игнорируются.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ingest
from app.cameras import load_cameras

DEFAULT_PORT = 8189
CAMS_TTL = 3.0                    # кэш списка камер, с
PHOTO_TIMEOUT = 5                 # таймаут скачивания фото, с
PHOTO_MAX_BYTES = 15 * 1024 * 1024
MAX_BODY = 64 * 1024 * 1024
_TZ_TAIL = re.compile(r"(Z|z|[+-]\d{2}:?\d{2})$")
_CAM_PATH = re.compile(r"/cameras/(\d+)(?:/|$)")


def parse_screenshot(url):
    """'http://192.168.66.104/cameras/140/screenshot/' -> ('192.168.66.104', 140) либо None."""
    try:
        u = urllib.parse.urlparse(str(url))
        m = _CAM_PATH.search(u.path or "")
        if not u.hostname or not m:
            return None
        return u.hostname, int(m.group(1))
    except ValueError:
        return None


def find_camera(ev, cams):
    """Включённая камера FindFace, соответствующая событию, либо None."""
    cam = ev.get("camera")
    ref = parse_screenshot(cam.get("screenshot")) if isinstance(cam, dict) else None
    if ref is None:
        return None
    host, cid = ref
    for c in cams:
        if (getattr(c, "type", None) == "findface" and c.enabled and c.host == host
                and c.ff_camera_id == cid):
            return c
    return None


def parse_event_time_msk(value):
    """created_date как есть: часовой пояс отбрасывается без пересчёта (время московское)."""
    s = _TZ_TAIL.sub("", str(value or "").strip())
    return ingest.parse_event_time(s)  # наивная строка -> без пересчёта; мусор -> текущее время


def parse_webhook_event(ev, cams):
    """Событие FindFace -> dict для вставки либо None (чужая/выключенная камера, нет номера).
    Без сети. Служебные ключи: _photo_url, _ff_id, _cam (в БД не пишутся)."""
    if not isinstance(ev, dict):
        return None
    lp = (ev.get("features") or {}).get("license_plate_number")
    if not isinstance(lp, dict):
        return None
    raw = lp.get("name")
    plate = ingest.normalize_plate(raw)
    if not plate or str(raw).strip().upper() in ("UNKNOWN", "NONE", "NULL", "N/A"):
        return None
    cam = find_camera(ev, cams)
    if cam is None:
        return None
    return {
        "plate": plate,
        "event_time": parse_event_time_msk(ev.get("created_date")),
        "camera_id": cam.id,
        "photo": None,
        "confidence": ingest.parse_confidence(lp.get("confidence")),
        "direction": None,
        "raw_plate": str(raw).strip(),
        "_photo_url": ev.get("fullframe") or None,
        "_ff_id": ev.get("id"),
        "_cam": cam,
    }


def _same_host(url, host):
    try:
        u = urllib.parse.urlparse(str(url))
        return u.scheme in ("http", "https") and bool(u.hostname) and u.hostname == host
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # редирект мог бы увести на чужой хост
        return None


def download_photo(url, host, dest_dir, name):
    """Скачивает фото в dest_dir/name. Только http(s) и только с host. -> имя файла либо None."""
    if not _same_host(url, host):
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(urllib.request.Request(url), timeout=PHOTO_TIMEOUT) as r:
            data = r.read(PHOTO_MAX_BYTES + 1)
        if not data or len(data) > PHOTO_MAX_BYTES:
            return None
        os.makedirs(dest_dir, exist_ok=True)
        tmp = os.path.join(dest_dir, name + ".part")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, os.path.join(dest_dir, name))
        return name
    except (OSError, ValueError, urllib.error.URLError) as e:
        print(f"findface: фото не скачано ({e!r})", flush=True)
        return None


def _is_dup(conn, row):
    return conn.execute("SELECT 1 FROM events WHERE camera_id=? AND plate=? AND event_time=? LIMIT 1",
                        (row["camera_id"], row["plate"], row["event_time"])).fetchone() is not None


def store_event(conn, row, photo_dir=None):
    """Дедуп + фото + вставка. -> id строки либо None (дубль)."""
    if _is_dup(conn, row):
        return None
    cam, url = row["_cam"], row.get("_photo_url")
    if url:
        safe = re.sub(r"[^0-9A-Za-z_-]", "", str(row.get("_ff_id") or "")) or str(int(time.time() * 1000))
        got = download_photo(url, cam.host, photo_dir or ingest.PHOTO_DIR, f"ff_{safe}.jpg")
        row["photo"] = got or (url if _same_host(url, cam.host) else None)
    eid = ingest.insert_row(conn, row)
    print(f"[{row['event_time']}] {cam.id} #{eid} {row['plate']} conf={row['confidence']}", flush=True)
    return eid


class _CamsCache:
    def __init__(self, getter, ttl=CAMS_TTL):
        self.getter, self.ttl, self._t, self._v = getter, ttl, 0.0, []
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if time.monotonic() - self._t >= self.ttl:
                try:
                    self._v = list(self.getter())
                except Exception as e:  # noqa: BLE001 — битый конфиг не должен ронять приём
                    print(f"findface: не удалось прочитать камеры: {e!r}", flush=True)
                self._t = time.monotonic()
            return self._v


def process_payload(payload, cams, db_url=None, photo_dir=None):
    """Список событий/одиночный dict -> число записанных строк."""
    events = payload if isinstance(payload, list) else [payload]
    rows = [r for r in (parse_webhook_event(e, cams) for e in events) if r]
    if not rows:
        return 0
    conn = ingest.open_db(db_url)
    n = 0
    try:
        for r in rows:
            try:
                n += store_event(conn, r, photo_dir) is not None
            except sqlite3.Error as e:
                print(f"findface: ошибка записи в БД: {e!r}", flush=True)
    finally:
        conn.close()
    return n


def make_server(port=None, get_cams=None, db_url=None, photo_dir=None, host="0.0.0.0"):
    """ThreadingHTTPServer (не запущен). port=0 — свободный порт."""
    if port is None:
        port = int(os.environ.get("FINDFACE_WEBHOOK_PORT") or DEFAULT_PORT)
    cache = _CamsCache(get_cams or load_cameras)

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code, text=b"ok"):
            self.send_response(code)
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text)

        def do_POST(self):  # noqa: N802
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > MAX_BODY:
                return self._reply(400, b"bad length")
            body = self.rfile.read(n)
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._reply(400, b"bad json")
            try:
                process_payload(payload, cache.get(), db_url, photo_dir)
            except Exception as e:  # noqa: BLE001
                print(f"findface: ошибка обработки: {e!r}", flush=True)
            self._reply(200)

        def log_message(self, *a):  # без шума (и без URL)
            pass

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def start_webhook(port=None, **kw):
    """Запускает сервер в потоке. -> сервер (stop: .shutdown(); .server_close()) либо None, если порт занят."""
    try:
        srv = make_server(port, **kw)
    except OSError as e:
        print(f"findface: не удалось занять порт вебхука {port or os.environ.get('FINDFACE_WEBHOOK_PORT') or DEFAULT_PORT}: "
              f"{e}. Приём FindFace отключён.", flush=True)
        return None
    threading.Thread(target=srv.serve_forever, name="findface-webhook", daemon=True).start()
    print(f"findface: вебхук слушает порт {srv.server_address[1]}", flush=True)
    return srv


def stop_webhook(srv):
    if srv is not None:
        srv.shutdown()
        srv.server_close()
