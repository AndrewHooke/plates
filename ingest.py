#!/usr/bin/env python3
"""Ingest: камеры (ISAPI alertStream) -> БД распознавания (SQLite).

Камеры берутся из cameras.json (путь — env CAMERAS_FILE, образец — cameras.example.json).

    python ingest.py                    # супервизор: по дочернему процессу на каждую enabled-камеру
    python ingest.py --camera CAM-103   # одна камера из cameras.json (так запускается каждый дочерний процесс)

Падение дочернего процесса -> перезапуск через RESTART_DELAY секунд. Ctrl+C / SIGTERM завершают всех.
Пароль камеры в логи не пишется. БД общая, SQLite в режиме WAL допускает параллельную запись.
"""
import argparse
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

from app.cameras import Camera, CameraConfigError, load_cameras

DB_URL = os.environ.get("RECOGNITION_DB_URL", "sqlite:///data/recognition.db")
PHOTO_DIR = os.environ.get("PHOTO_DIR", "data/photos")
RESTART_DELAY = 5  # пауза перед перезапуском упавшего дочернего процесса, с

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plate TEXT,
    event_time TEXT,
    camera_id TEXT,
    photo TEXT,
    confidence REAL,
    direction TEXT,
    raw_plate TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_time ON events(event_time);
CREATE INDEX IF NOT EXISTS ix_events_cam_time ON events(camera_id, event_time);
"""

# латинские двойники -> кириллица
_LAT2CYR = str.maketrans("ABEKMHOPCTYX", "АВЕКМНОРСТУХ")


def normalize_plate(raw):
    """strip, upper, без пробелов и '-', латинские двойники -> кириллица."""
    if raw is None:
        return ""
    s = re.sub(r"[\s\-]+", "", str(raw).strip().upper())
    return s.translate(_LAT2CYR)


def parse_event_time(value, received_at=None):
    """XML dateTime (возможна таймзона) -> наивное локальное 'YYYY-MM-DD HH:MM:SS'.
    При ошибке разбора — время получения."""
    fallback = (received_at or datetime.now())
    if isinstance(fallback, str):
        try:
            fallback = datetime.fromisoformat(fallback)
        except ValueError:
            fallback = datetime.now()
    try:
        v = str(value).strip()
        if v.endswith(("Z", "z")):
            v = v[:-1] + "+00:00"
        # +0300 -> +03:00 (старые python не понимают без двоеточия)
        v = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", v)
        # дробные секунды произвольной длины -> 6 знаков
        v = re.sub(r"(\.\d+)", lambda m: (m.group(1) + "000000")[:7], v, count=1)
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
    except (ValueError, TypeError):
        dt = fallback
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_confidence(value):
    """confidenceLevel 0..100 -> 0..1; нет/мусор -> None."""
    if value is None:
        return None
    try:
        c = float(str(value).strip())
    except ValueError:
        return None
    if c > 1:
        c /= 100.0
    return round(max(0.0, min(1.0, c)), 4)


def event_to_row(ev, camera_id):
    """Событие listener -> dict для вставки, либо None, если номер пустой/unknown."""
    raw = ev.get("plate") or ev.get("original_plate")
    plate = normalize_plate(raw)
    if not plate or str(raw).strip().upper() in ("UNKNOWN", "NONE", "NULL", "N/A"):
        return None
    stamp = ev.get("stamp")
    return {
        "plate": plate,
        "event_time": parse_event_time(ev.get("event_time"), ev.get("received_at")),
        "camera_id": camera_id,
        "photo": f"{stamp}_0.jpg" if stamp else None,
        "confidence": parse_confidence(ev.get("confidence")),
        "direction": ev.get("direction"),
        "raw_plate": (str(raw).strip() if raw is not None else None),
    }


def sqlite_path(url):
    if not url.startswith("sqlite:///"):
        raise SystemExit(f"ingest поддерживает только sqlite:/// URL, получено: {url}")
    return url[len("sqlite:///"):]


def open_db(url=None):
    path = sqlite_path(url or DB_URL)
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


INSERT = ("INSERT INTO events (plate, event_time, camera_id, photo, confidence, direction, raw_plate) "
          "VALUES (:plate, :event_time, :camera_id, :photo, :confidence, :direction, :raw_plate)")


def insert_row(conn, row):
    cur = conn.execute(INSERT, row)
    conn.commit()
    return cur.lastrowid


# ---------------------------------------------------------------- одна камера
def child_env(cam: Camera, base=None) -> dict:
    """Окружение дочернего процесса: параметры камеры для anpr_listener."""
    env = dict(base if base is not None else os.environ)
    env.update(CAMERA_HOST=cam.address, CAMERA_USER=cam.user, CAMERA_PASSWORD=cam.password)
    return env


def run_camera(cam: Camera):
    """Слушает одну камеру и пишет события в БД с camera_id из конфига."""
    for k, v in child_env(cam).items():  # anpr_listener читает env при импорте
        os.environ[k] = v
    os.environ.setdefault("ANPR_SAVE_PICTURES", "1")
    os.environ.setdefault("ANPR_SAVE_DIR", PHOTO_DIR)
    os.makedirs(os.environ["ANPR_SAVE_DIR"], exist_ok=True)
    import anpr_listener

    if not cam.password:
        raise SystemExit(f"ingest: у камеры {cam.id} в cameras.json не задан password")
    conn = open_db()
    print(f"ingest: камера {cam.id} ({cam.address}) -> {sqlite_path(DB_URL)}; "
          f"фото -> {os.environ['ANPR_SAVE_DIR']}", flush=True)

    def on_event(ev):
        row = event_to_row(ev, cam.id)
        if row is None:
            return
        try:
            eid = insert_row(conn, row)
        except sqlite3.Error as e:
            print(f"ingest[{cam.id}]: ошибка записи в БД: {e!r}", flush=True)
            return
        print(f"[{row['event_time']}] {cam.id} #{eid} {row['plate']} conf={row['confidence']}", flush=True)

    anpr_listener.listen(on_event)


# ---------------------------------------------------------------- супервизор
def supervise(cams, restart_delay=RESTART_DELAY, spawn=None, sleep=time.sleep, stop=None):
    """Запускает по процессу на камеру, перезапускает упавшие, по сигналу завершает все.
    `spawn(cam)` -> Popen-подобный объект (poll/terminate/wait/kill); `stop` — threading.Event-подобный."""
    spawn = spawn or _spawn_child
    stopping = stop or _StopFlag()
    if stop is None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stopping.set())
    procs, restart_at = {}, {}
    for c in cams:
        procs[c.id] = spawn(c)
        print(f"ingest: запущена камера {c.id} ({c.address})", flush=True)
    try:
        while not stopping.is_set():
            now = time.monotonic()
            for c in cams:
                p = procs.get(c.id)
                if p is not None and p.poll() is not None:
                    print(f"ingest: камера {c.id} завершилась (код {p.poll()}), перезапуск через {restart_delay} с",
                          flush=True)
                    procs[c.id], restart_at[c.id] = None, now + restart_delay
                if procs.get(c.id) is None and now >= restart_at.get(c.id, 0):
                    procs[c.id] = spawn(c)
                    print(f"ingest: камера {c.id} перезапущена", flush=True)
            sleep(0.5)
    finally:
        print("ingest: остановка...", flush=True)
        live = [p for p in procs.values() if p is not None]
        for p in live:
            if p.poll() is None:
                p.terminate()
        for p in live:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


class _StopFlag:
    def __init__(self):
        self._v = False

    def set(self):
        self._v = True

    def is_set(self):
        return self._v


def _spawn_child(cam: Camera):
    return subprocess.Popen([sys.executable, os.path.abspath(__file__), "--camera", cam.id],
                            env=child_env(cam))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--camera", metavar="ID", help="слушать только одну камеру из cameras.json")
    a = ap.parse_args(argv)
    try:
        cams = load_cameras()
    except CameraConfigError as e:
        raise SystemExit(f"ingest: ошибка конфигурации камер: {e}")
    if a.camera:
        cam = next((c for c in cams if c.id == a.camera), None)
        if cam is None:
            raise SystemExit(f"ingest: камера «{a.camera}» не найдена в cameras.json")
        return run_camera(cam)
    active = [c for c in cams if c.enabled]
    if not active:
        raise SystemExit("ingest: нет камер для запуска — добавьте включённые камеры в cameras.json "
                         "(образец: cameras.example.json)")
    supervise(active)


if __name__ == "__main__":
    main()
