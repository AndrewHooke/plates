"""Конфигурация камер: файл cameras.json (путь — env CAMERAS_FILE).

Формат: {"cameras":[{"id":"CAM-103","name":"Зона АЧС-1","host":"192.168.1.3","port":80,
                     "user":"admin","password":"...","enabled":true}, ...]}
Обязательны id и host; port (по умолчанию 80) и enabled (по умолчанию true) опциональны.
Модуль не зависит от остального приложения — его использует и бэкенд, и ingest.py.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_FILE = "cameras.json"


class CameraConfigError(Exception):
    """Ошибка в cameras.json (сообщение понятно оператору)."""


@dataclass(frozen=True)
class Camera:
    id: str
    name: str
    host: str
    port: int = 80
    user: str = "admin"
    password: str = ""
    enabled: bool = True

    @property
    def address(self) -> str:
        """host или host:port (для URL камеры)."""
        return self.host if self.port == 80 else f"{self.host}:{self.port}"

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "host": self.host}


def cameras_path() -> Path:
    p = Path(os.environ.get("CAMERAS_FILE") or DEFAULT_FILE)
    return p if p.is_absolute() else BASE_DIR / p


def _str(item: dict, key: str, where: str, required: bool = False, default: str = "") -> str:
    v = item.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise CameraConfigError(f"{where}: не задано обязательное поле «{key}»")
        return default
    if not isinstance(v, (str, int)) or isinstance(v, bool):
        raise CameraConfigError(f"{where}: поле «{key}» должно быть строкой")
    return str(v).strip() if key != "password" else str(v)


def parse_cameras(data, source: str = "cameras.json") -> list[Camera]:
    if not isinstance(data, dict) or not isinstance(data.get("cameras"), list):
        raise CameraConfigError(f'{source}: ожидается объект вида {{"cameras": [ ... ]}}')
    out: list[Camera] = []
    seen: set[str] = set()
    for i, item in enumerate(data["cameras"], 1):
        where = f"{source}, камера №{i}"
        if not isinstance(item, dict):
            raise CameraConfigError(f"{where}: ожидается объект")
        cid = _str(item, "id", where, required=True)
        where = f"{source}, камера «{cid}»"
        if cid in seen:
            raise CameraConfigError(f"{source}: повторяющийся id «{cid}» — идентификаторы должны быть уникальны")
        seen.add(cid)
        host = _str(item, "host", where, required=True)
        port = item.get("port", 80)
        if port is None:
            port = 80
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise CameraConfigError(f"{where}: port должен быть целым числом 1..65535")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise CameraConfigError(f"{where}: enabled должен быть true или false")
        out.append(Camera(id=cid, name=_str(item, "name", where, default=cid) or cid, host=host, port=port,
                          user=_str(item, "user", where, default="admin") or "admin",
                          password=_str(item, "password", where), enabled=enabled))
    return out


def load_cameras(path: Path | str | None = None) -> list[Camera]:
    """Читает и проверяет файл камер. Нет файла / пустой файл -> [] (не ошибка)."""
    p = Path(path) if path else cameras_path()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as e:
        raise CameraConfigError(f"{p}: не удалось прочитать файл камер ({e.__class__.__name__})") from e
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except ValueError as e:
        raise CameraConfigError(f"{p}: некорректный JSON ({e})") from e
    return parse_cameras(data, str(p))


# ---- кэш для бэкенда: читается один раз при старте (reload) ----
_configured: list[Camera] | None = None


def reload() -> list[Camera]:
    global _configured
    _configured = load_cameras()
    return _configured


def configured() -> list[Camera]:
    return _configured if _configured is not None else reload()


def configured_ids() -> list[str]:
    return [c.id for c in configured()]
