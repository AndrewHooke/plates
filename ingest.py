#!/usr/bin/env python3
"""Ingest: камеры -> БД распознавания (SQLite).

iFlow-камеры опрашиваются по ISAPI alertStream (anpr_listener.py),
DAHUA-камеры — по eventManager.cgi (dahua_listener.py); к обеим приложение
подключается само, поэтому на каждую включённую такую камеру заводится
свой дочерний процесс. FindFace Multi, наоборот, сам присылает вебхуки.

Камеры берутся из списка камер приложения (load_cameras), список перечитывается без перезапуска.
Приём вебхуков FindFace Multi (app/findface.py) поднимается в супервизоре (порт env FINDFACE_WEBHOOK_PORT, 8189).

    python ingest.py                    # супервизор: по дочернему процессу на каждую камеру iflow/dahua + вебхук FindFace
    python ingest.py --camera CAM-103   # одна камера (так запускается каждый дочерний процесс)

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

from app.schema import init_schema
from app.cameras import Camera, CameraConfigError, load_cameras

DB_URL = os.environ.get("RECOGNITION_DB_URL", "sqlite:///data/recognition.db")
PHOTO_DIR = os.environ.get("PHOTO_DIR", "data/photos")
RESTART_DELAY = 5  # пауза перед перезапуском упавшего дочернего процесса, с
# типы камер, к которым приложение подключается само (по процессу на камеру);
# findface сюда не входит — его события приходят вебхуками
POLL_TYPES = ("iflow", "dahua")

# кириллические двойники -> латиница (камера отдаёт номера латиницей)
_CYR2LAT = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")


def normalize_plate(raw):
    """strip, upper, без пробелов и '-', кириллические двойники -> латиница."""
    if raw is None:
        return ""
    s = re.sub(r"[\s\-]+", "", str(raw).strip().upper())
    return s.translate(_CYR2LAT)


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
    init_schema(conn)  # CREATE IF NOT EXISTS — совместимо с инициализацией бэкендом
    return conn


INSERT = ("INSERT INTO events (plate, event_time, camera_id, photo, confidence, direction, raw_plate) "
          "VALUES (:plate, :event_time, :camera_id, :photo, :confidence, :direction, :raw_plate)")


def insert_row(conn, row):
    cur = conn.execute(INSERT, row)
    conn.commit()
    return cur.lastrowid


# ---------------------------------------------------------------- одна камера
def child_env(cam: Camera, base=None) -> dict:
    """Окружение дочернего процесса: параметры камеры для listener'а соответствующего типа."""
    env = dict(base if base is not None else os.environ)
    if cam.type == "dahua":
        env.update(DAHUA_HOST=cam.host, DAHUA_PORT=str(cam.port),
                   DAHUA_USER=cam.user, DAHUA_PASSWORD=cam.password)
    else:
        env.update(CAMERA_HOST=cam.address, CAMERA_USER=cam.user, CAMERA_PASSWORD=cam.password)
    return env


def run_camera(cam: Camera):
    """Слушает одну камеру и пишет события в БД с camera_id из конфига."""
    for k, v in child_env(cam).items():  # listener читает env при импорте
        os.environ[k] = v

    if not cam.password:
        raise SystemExit(f"ingest: у камеры {cam.id} в cameras.json не задан password")

    if cam.type == "dahua":
        import dahua_listener
        listen = dahua_listener.listen
        target = sqlite_path(DB_URL)
    else:
        os.environ.setdefault("ANPR_SAVE_PICTURES", "1")
        os.environ.setdefault("ANPR_SAVE_DIR", PHOTO_DIR)
        os.makedirs(os.environ["ANPR_SAVE_DIR"], exist_ok=True)
        import anpr_listener
        listen = anpr_listener.listen
        target = f"{sqlite_path(DB_URL)}; фото -> {os.environ['ANPR_SAVE_DIR']}"

    conn = open_db()
    print(f"ingest: камера {cam.id} ({cam.type} {cam.address}) -> {target}", flush=True)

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

    listen(on_event)


# ---------------------------------------------------------------- супервизор
RECONCILE_INTERVAL = 3  # период сверки с актуальным списком камер, с


def _fingerprint(c) -> tuple:
    """Изменение любого из этих полей = перезапуск дочернего процесса."""
    return (c.id, c.host, c.port, c.user, c.password)


def _desired(cams) -> dict:
    return {c.id: c for c in cams if c.enabled and getattr(c, "type", "iflow") in POLL_TYPES}


def supervise(get_cams=None, restart_delay=RESTART_DELAY, spawn=None, sleep=time.sleep, stop=None,
              reconcile_interval=RECONCILE_INTERVAL, webhook=None):
    """Держит по процессу на каждую включённую камеру iflow, сверяясь со списком раз в reconcile_interval:
    новые — запуск, исчезнувшие/выключенные/изменённые — остановка (изменённые запускаются заново),
    упавшие — перезапуск через restart_delay. Камер нет — просто ждёт (нужен вебхуку FindFace и будущим камерам).
    `get_cams()` -> список Camera (по умолчанию load_cameras); `spawn(cam)` -> Popen-подобный объект;
    `stop` — threading.Event-подобный; `webhook`: None — запустить сервер FindFace, False — не запускать."""
    get_cams = get_cams or load_cameras
    spawn = spawn or _spawn_child
    stopping = stop or _StopFlag()
    if stop is None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stopping.set())
    srv = None
    if webhook is None:
        from app import findface
        srv = findface.start_webhook()
    procs, prints, restart_at, want = {}, {}, {}, {}
    next_reco = 0.0

    def terminate(cid):
        p = procs.pop(cid, None)
        prints.pop(cid, None)
        restart_at.pop(cid, None)
        if p is not None and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    try:
        while not stopping.is_set():
            now = time.monotonic()
            if now >= next_reco:
                next_reco = now + reconcile_interval
                try:
                    want = _desired(get_cams())
                except Exception as e:  # noqa: BLE001 — битый конфиг: работаем со старым списком
                    print(f"ingest: не удалось прочитать список камер: {e!r}", flush=True)
                for cid in list(procs):
                    if cid not in want or prints[cid] != _fingerprint(want[cid]):
                        print(f"ingest: камера {cid} удалена/выключена/изменена — остановка", flush=True)
                        terminate(cid)
            for cid, c in want.items():
                p = procs.get(cid, False)
                if p is not False and p is not None and p.poll() is not None:
                    print(f"ingest: камера {cid} завершилась (код {p.poll()}), перезапуск через {restart_delay} с",
                          flush=True)
                    procs[cid], restart_at[cid] = None, now + restart_delay
                    p = None
                if (p is False or p is None) and now >= restart_at.get(cid, 0):
                    procs[cid], prints[cid] = spawn(c), _fingerprint(c)
                    print(f"ingest: {'перезапущена' if p is None else 'запущена'} камера {cid} ({c.address})",
                          flush=True)
            sleep(0.5)
    finally:
        print("ingest: остановка...", flush=True)
        if srv is not None:
            from app import findface
            findface.stop_webhook(srv)
        for cid in list(procs):
            terminate(cid)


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
    ap.add_argument("--camera", metavar="ID", help="слушать только одну камеру iflow (из списка камер приложения)")
    a = ap.parse_args(argv)
    if a.camera:
        try:
            cams = load_cameras()
        except CameraConfigError as e:
            raise SystemExit(f"ingest: ошибка конфигурации камер: {e}")
        cam = next((c for c in cams if c.id == a.camera and getattr(c, "type", "iflow") in POLL_TYPES), None)
        if cam is None:
            raise SystemExit(f"ingest: камера iflow/dahua «{a.camera}» не найдена в списке камер")
        return run_camera(cam)
    supervise()


if __name__ == "__main__":
    main()
