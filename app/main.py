"""Точка входа: uvicorn app.main:app"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import auth, cameras, db, local, notify
from .config import BASE_DIR
from .db import DBUnavailable
from .routers.admin import router as admin_router
from .routers.api import public_router, router
from .routers.auth import router as auth_router
from .routers.me import router as me_router
from .routers.watch import router as watch_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("svetofor")
STATIC_DIR = BASE_DIR / "static"


def run_cleanup() -> None:
    try:
        log.info("cleanup: %s", local.cleanup())
    except Exception:  # фоновая задача не должна валить приложение
        log.exception("cleanup failed")


def start_ingest(cams) -> subprocess.Popen | None:
    """Приём номеров с камер запускается вместе с приложением (отключить: INGEST_AUTOSTART=0)."""
    if os.environ.get("INGEST_AUTOSTART", "1") == "0":
        log.info("ingest: автозапуск отключён (INGEST_AUTOSTART=0)")
        return None
    proc = subprocess.Popen([sys.executable, str(BASE_DIR / "ingest.py")], cwd=BASE_DIR)
    log.info("ingest: запущен вместе с приложением (pid %d)", proc.pid)
    return proc


def stop_ingest(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()  # ingest сам останавливает дочерние процессы камер
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()


@asynccontextmanager
async def lifespan(app: FastAPI):
    cams = cameras.reload()  # CameraConfigError -> приложение не стартует, сообщение понятно
    if cams:
        log.info("cameras: %d камер в БД приложения: %s", len(cams),
                 ", ".join(f"{c.id}{'' if c.enabled else ' (отключена)'}" for c in cams))
    else:
        log.warning("cameras: камеры не настроены — добавьте их в админ-разделе (или положите cameras.json "
                    "для первичного импорта)")
    scheduler = BackgroundScheduler()
    try:
        local.init()
        auth.bootstrap_admin_from_env()
        if db.init_events_db():
            log.info("БД событий не найдена — создана пустая схема")
        run_cleanup()
        scheduler.add_job(run_cleanup, "interval", hours=1, id="cleanup")
        scheduler.start()
    except Exception:
        log.exception("startup init failed")
    ingest_proc = None
    try:
        ingest_proc = start_ingest(cams)
    except Exception:
        log.exception("ingest: не удалось запустить приём номеров")
    notifier = None
    try:
        if notify.smtp_settings() is not None:
            notifier = notify.Notifier().start()
            log.info("notify: рассылка уведомлений включена (опрос раз в %d с)", notify.poll_seconds())
        else:
            log.info("notify: рассылка уведомлений выключена (SMTP_HOST не задан)")
    except Exception:
        log.exception("notify: не удалось запустить рассылку уведомлений")
    yield
    stop_ingest(ingest_proc)
    if notifier is not None:
        notifier.stop()
    if scheduler.running:
        scheduler.shutdown(wait=False)


app = FastAPI(title="Светофор", lifespan=lifespan)
app.include_router(public_router)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(router)
app.include_router(watch_router)
app.include_router(me_router)


@app.exception_handler(DBUnavailable)
async def _db_unavailable(_: Request, exc: DBUnavailable):
    return JSONResponse({"detail": str(exc)}, status_code=503)


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")
