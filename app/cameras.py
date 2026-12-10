"""Конфигурация камер: хранится в таблице cameras локальной БД приложения (app.local).

cameras.json (путь — env CAMERAS_FILE) — только источник разового первичного импорта: пока в meta
нет флага 'cameras_seeded', файл (если он есть) переносится в таблицу, затем флаг выставляется.
Формат файла: {"cameras":[{"id":"CAM-103","name":"Зона АЧС-1","type":"iflow","host":"192.168.1.3",
  "port":80,"user":"admin","password":"...","enabled":true}, ...]}; для type=findface вместо порта/пароля
нужен ff_camera_id (id камеры на сервере FindFace Multi, host — адрес сервера).
Для type=dahua — как для iflow (host, port, user, password): приложение само подключается
к камере и читает поток событий eventManager.cgi.
Обязательны id и host; type (по умолчанию iflow), port (80) и enabled (true) опциональны.
Модуль не импортирует fastapi — его использует и бэкенд, и ingest.py (отдельный процесс).
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_FILE = "cameras.json"
CAMERA_TYPES = ("iflow", "findface", "dahua")
SEEDED_KEY = "cameras_seeded"


class CameraConfigError(Exception):
    """Ошибка в cameras.json (сообщение понятно оператору)."""


@dataclass(frozen=True)
class Camera:
    id: str
    name: str
    host: str
    type: str = "iflow"  # 'iflow' | 'findface' | 'dahua'
    port: int = 80
    user: str = "admin"
    password: str = ""
    enabled: bool = True
    ff_camera_id: int | None = None

    @property
    def address(self) -> str:
        """host или host:port (для URL камеры)."""
        return self.host if self.port == 80 else f"{self.host}:{self.port}"

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "host": self.host, "type": self.type,
                "ff_camera_id": self.ff_camera_id}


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
        ctype = item.get("type") or "iflow"
        if ctype not in CAMERA_TYPES:
            raise CameraConfigError(f"{where}: type должен быть «iflow», «findface» или «dahua»")
        ff = item.get("ff_camera_id")
        if ctype == "findface" and (isinstance(ff, bool) or not isinstance(ff, int) or ff <= 0):
            raise CameraConfigError(f"{where}: для findface нужен ff_camera_id — целое число больше 0")
        if ctype != "findface":
            ff = None
        port = item.get("port", 80)
        if port is None:
            port = 80
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise CameraConfigError(f"{where}: port должен быть целым числом 1..65535")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise CameraConfigError(f"{where}: enabled должен быть true или false")
        out.append(Camera(id=cid, name=_str(item, "name", where, default=cid) or cid, host=host, type=ctype,
                          ff_camera_id=ff, port=port,
                          user=_str(item, "user", where, default="admin") or "admin",
                          password=_str(item, "password", where), enabled=enabled))
    return out


def read_cameras_file(path: Path | str) -> list[Camera] | None:
    """Читает и проверяет файл камер. Нет файла -> None; пустой файл -> []."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as e:
        raise CameraConfigError(f"{p}: не удалось прочитать файл камер ({e.__class__.__name__})") from e
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except ValueError as e:
        raise CameraConfigError(f"{p}: некорректный JSON ({e})") from e
    return parse_cameras(data, str(p))


def seed_from_file() -> None:
    """Разовый импорт cameras.json в таблицу (если флаг не стоит и файл есть)."""
    from . import local  # локально: local тянет config, а тот — .env
    if local.meta_get(SEEDED_KEY):
        return
    cams = read_cameras_file(cameras_path())
    if cams is None:
        return  # файла нет — флаг не ставим: файл может появиться позже
    local.cameras_seed([asdict(c) for c in cams])


def load_cameras(path: Path | str | None = None) -> list[Camera]:
    """С путём — разбор файла (нет файла / пустой -> []). Без пути — камеры из БД приложения
    (с разовым сидированием из cameras.json)."""
    if path:
        return read_cameras_file(path) or []
    from . import local
    seed_from_file()
    return [Camera(**d) for d in local.cameras_list()]


# ---- кэш приложения: читается при старте и после каждой мутации (reload) ----
_configured: list[Camera] | None = None


def reload() -> list[Camera]:
    global _configured
    _configured = load_cameras()
    return _configured


def configured() -> list[Camera]:
    return _configured if _configured is not None else reload()


def configured_ids() -> list[str]:
    return [c.id for c in configured()]
