"""Прокси фото: BLOB / http(s)-URL / путь относительно PHOTO_DIR."""
from __future__ import annotations

import base64
import mimetypes
import re
from pathlib import Path

from .config import get_settings

_SUFFIX = re.compile(r"_(\d+)(\.[A-Za-z0-9]+)$")


def image_url(event_id, n: int = 0) -> str:
    return f"/api/photo/{event_id}/image?n={n}"


def kind(photo) -> str | None:
    if photo is None or photo == b"" or photo == "":
        return None
    if isinstance(photo, (bytes, bytearray, memoryview)):
        return "blob"
    if str(photo).lower().startswith(("http://", "https://")):
        return "url"
    return "path"


def safe_path(rel: str) -> Path | None:
    """Путь внутри PHOTO_DIR или None (path traversal, абсолютные пути, симлинки наружу)."""
    if "\x00" in rel:
        return None
    root = get_settings().photo_dir.resolve()
    p = (root / rel).resolve()
    if p == root or not p.is_relative_to(root):
        return None
    return p


def nth_name(name: str, n: int) -> str | None:
    if n == 0:
        return name
    m = _SUFFIX.search(name)
    return _SUFFIX.sub(f"_{n}{m.group(2)}", name) if m else None


def read_image(photo, n: int):
    """(bytes, mime), либо строка-URL для редиректа, либо None."""
    k = kind(photo)
    if k == "blob":
        if n != 0:
            return None
        data = bytes(photo)
        return data, _sniff(data)
    if k == "url":
        return str(photo) if n == 0 else None
    if k == "path":
        name = nth_name(str(photo), n)
        p = safe_path(name) if name else None
        if p is None or not p.is_file():
            return None
        return p.read_bytes(), mimetypes.guess_type(p.name)[0] or "image/jpeg"
    return None


def _sniff(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


def describe(event_id, photo) -> dict | None:
    k = kind(photo)
    if k is None:
        return None
    if k == "url":
        return {"url": str(photo)}
    if k == "blob":
        data = bytes(photo)
        return {"base64": base64.b64encode(data).decode(), "mime": _sniff(data)}
    return {"url": image_url(event_id, 0)}
