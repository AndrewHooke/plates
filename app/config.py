"""Конфигурация из переменных окружения (+ простой загрузчик .env)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Жёсткие системные константы (не настраиваются).
MAX_LOOKBACK_MINUTES = 28800  # 20 дней — потолок жизни вируса АЧС вне носителя
EXPIRY_DAYS = 20
HISTORY_DAYS_OPTIONS = [1, 2, 3, 5]
HISTORY_DAYS_DEFAULT = 2
HISTORY_DAYS_MAX = 5
RETENTION_DAYS = 30  # срок жизни локальных исключений и журнала
DIRTY_CONFIDENCE = 0.75


def load_dotenv(path: Path) -> None:
    """Минимальный загрузчик .env: KEY=VALUE, не перезаписывает уже заданные переменные."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv(BASE_DIR / ".env")


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    db_url: str
    table: str
    col_id: str
    col_plate: str
    col_time: str
    col_camera: str
    col_photo: str
    col_confidence: str
    col_camera_name: str
    photo_dir: Path
    local_db_path: str
    fuzzy_threshold: float
    history_limit: int
    poll_interval_seconds: int
    camera_names: dict


def get_settings() -> Settings:
    """Читает env при каждом вызове (дёшево; удобно для тестов)."""
    e = os.environ.get
    try:
        names = json.loads(e("CAMERA_NAMES") or "{}")
        if not isinstance(names, dict):
            names = {}
    except ValueError:
        names = {}
    return Settings(
        db_url=e("RECOGNITION_DB_URL") or "sqlite:///data/recognition.db",
        table=e("DB_TABLE") or "events",
        col_id=e("COL_ID") or "id",
        col_plate=e("COL_PLATE") or "plate",
        col_time=e("COL_TIME") or "event_time",
        col_camera=e("COL_CAMERA") or "camera_id",
        col_photo=e("COL_PHOTO") or "photo",
        col_confidence=e("COL_CONFIDENCE") or "",
        col_camera_name=e("COL_CAMERA_NAME") or "",
        photo_dir=Path(e("PHOTO_DIR") or "data/photos"),
        local_db_path=e("LOCAL_DB_PATH") or "data/local.db",
        fuzzy_threshold=_float("FUZZY_THRESHOLD", 0.80),
        history_limit=_int("HISTORY_LIMIT", 1000),
        poll_interval_seconds=min(10, max(5, _int("POLL_INTERVAL_SECONDS", 7))),
        camera_names={str(k): str(v) for k, v in names.items()},
    )
