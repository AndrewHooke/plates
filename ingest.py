#!/usr/bin/env python3
"""Ingest: камера (ISAPI alertStream) -> БД распознавания (SQLite).

    python ingest.py                  # слушать камеру (CAMERA_HOST/USER/PASSWORD)
    python ingest.py --demo           # демо: история за ~6 дней + новые события каждые несколько секунд
    python ingest.py --demo --seed-only   # только заполнить историю и выйти

Одна камера = один процесс; для нескольких камер запускайте несколько процессов
с разными CAMERA_HOST / CAMERA_ID (БД общая, SQLite в режиме WAL).
"""
import argparse
import os
import random
import re
import sqlite3
import sys
from datetime import datetime, timedelta

DB_URL = os.environ.get("RECOGNITION_DB_URL", "sqlite:///data/recognition.db")
PHOTO_DIR = os.environ.get("PHOTO_DIR", "data/photos")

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


def default_camera_id(host=None):
    cid = os.environ.get("CAMERA_ID")
    if cid:
        return cid
    host = host or os.environ.get("CAMERA_HOST", "192.168.1.3")
    return "CAM-" + host.strip().split(".")[-1]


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


# ---------------------------------------------------------------- live
def run_live():
    os.environ.setdefault("ANPR_SAVE_PICTURES", "1")
    os.environ.setdefault("ANPR_SAVE_DIR", PHOTO_DIR)
    os.makedirs(os.environ["ANPR_SAVE_DIR"], exist_ok=True)
    import anpr_listener  # импорт после выставления env (читается при импорте)

    if not anpr_listener.PASSWORD:
        raise SystemExit("Задайте CAMERA_PASSWORD")
    camera_id = default_camera_id(anpr_listener.HOST)
    conn = open_db()
    print(f"ingest: камера {anpr_listener.HOST} как {camera_id} -> {sqlite_path(DB_URL)}; "
          f"фото -> {os.environ['ANPR_SAVE_DIR']}", flush=True)

    def on_event(ev):
        row = event_to_row(ev, camera_id)
        if row is None:
            return
        try:
            eid = insert_row(conn, row)
        except sqlite3.Error as e:
            print(f"ingest: ошибка записи в БД: {e!r}", flush=True)
            return
        print(f"[{row['event_time']}] #{eid} {row['plate']} conf={row['confidence']}", flush=True)

    anpr_listener.listen(on_event)


# ---------------------------------------------------------------- demo
DEMO_CAMERAS = ["CAM-103", "CAM-104", "CAM-105", "CAM-106", "CAM-107"]
_LETTERS = "АВЕКМНОРСТУХ"
_REGIONS = ["77", "97", "197", "177", "99", "50", "150", "750", "78", "178", "47", "23", "161"]


def _rand_plate(rng):
    return (rng.choice(_LETTERS) + "".join(rng.choice("0123456789") for _ in range(3))
            + rng.choice(_LETTERS) + rng.choice(_LETTERS) + rng.choice(_REGIONS))


def _dirty(plate, rng):
    """Грязный вариант: нечитаемые символы '_' или обрезка."""
    kind = rng.choice(["us", "us", "trunc", "q"])
    chars = list(plate)
    if kind == "us":
        for i in rng.sample(range(len(chars)), rng.choice([1, 1, 2])):
            chars[i] = "_"
    elif kind == "q":
        chars[rng.randrange(len(chars))] = "?"
    else:
        chars = chars[:rng.choice([6, 7])]
    return "".join(chars)


class DemoGenerator:
    def __init__(self, seed=None):
        self.rng = random.Random(seed)
        # пул «повторяющихся» машин, чтобы на разных камерах были совпадения
        self.pool = [_rand_plate(self.rng) for _ in range(60)]

    def make(self, when, camera=None):
        r = self.rng
        cam = camera or r.choice(DEMO_CAMERAS)
        plate = r.choice(self.pool) if r.random() < 0.55 else _rand_plate(r)
        raw = plate
        if r.random() < 0.18:
            plate = _dirty(plate, r)
            raw = plate
            conf = round(r.uniform(0.35, 0.74), 2)
        else:
            conf = round(r.uniform(0.80, 0.99), 2)
        return {
            "plate": plate,
            "event_time": when.strftime("%Y-%m-%d %H:%M:%S"),
            "camera_id": cam,
            "photo": None,
            "confidence": conf,
            "direction": r.choice(["forward", "reverse"]),
            "raw_plate": raw,
        }


def seed_history(conn, gen, days=6, count=700):
    now = datetime.now()
    times = sorted(now - timedelta(seconds=gen.rng.uniform(30, days * 86400)) for _ in range(count))
    for t in times:
        conn.execute(INSERT, gen.make(t))
    conn.commit()
    return count


def run_demo(seed_only=False, interval=(3, 9)):
    import time
    conn = open_db()
    gen = DemoGenerator()
    n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if n == 0 or seed_only:
        print(f"demo: добавлено {seed_history(conn, gen)} исторических событий -> {sqlite_path(DB_URL)}", flush=True)
    else:
        print(f"demo: в БД уже {n} событий, историю не добавляю", flush=True)
    if seed_only:
        return
    print("demo: генерирую новые события (Ctrl+C для выхода)", flush=True)
    try:
        while True:
            time.sleep(gen.rng.uniform(*interval))
            row = gen.make(datetime.now())
            eid = insert_row(conn, row)
            print(f"[{row['event_time']}] #{eid} {row['camera_id']} {row['plate']} conf={row['confidence']}", flush=True)
    except KeyboardInterrupt:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demo", action="store_true", help="демо-события без камеры")
    ap.add_argument("--seed-only", action="store_true", help="с --demo: только история, затем выход")
    a = ap.parse_args(argv)
    if a.seed_only and not a.demo:
        ap.error("--seed-only работает только вместе с --demo")
    if a.demo:
        run_demo(seed_only=a.seed_only)
    else:
        run_live()


if __name__ == "__main__":
    main()
