"""Нормализация ГРЗ, определение «грязного» номера, проверка по чёрному списку."""
from __future__ import annotations

from rapidfuzz import process
from rapidfuzz.distance import Levenshtein

from .config import DIRTY_CONFIDENCE

# кириллические двойники -> латиница (камера отдаёт номера латиницей)
_CYR2LAT = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")


def normalize_plate(plate: str | None) -> str:
    if not plate:
        return ""
    p = str(plate).strip().upper().replace(" ", "").replace("-", "")
    return p.translate(_CYR2LAT)


def normalize_confidence(conf) -> float | None:
    """В 0..1; значения >1 считаются процентами."""
    if conf is None:
        return None
    try:
        c = float(conf)
    except (TypeError, ValueError):
        return None
    if c > 1:
        c /= 100.0
    return c


def is_dirty(plate: str, confidence=None) -> bool:
    c = normalize_confidence(confidence)
    return len(plate) < 8 or "_" in plate or "?" in plate or (c is not None and c < DIRTY_CONFIDENCE)


def fuzzy_match(plate: str, blacklist: dict, threshold: float, limit: int = 5) -> list[dict]:
    """blacklist: {нормализованный номер: запись}. Возвращает кандидатов по убыванию similarity."""
    if not blacklist:
        return []
    found = process.extract(
        plate, list(blacklist.keys()),
        scorer=Levenshtein.normalized_similarity, score_cutoff=threshold, limit=limit,
    )
    out = []
    for cand, score, _ in found:
        e = blacklist[cand]
        out.append({
            "plate": cand,
            "camera_id": e.get("camera_id"),
            "time": e["event_time"].strftime("%Y-%m-%dT%H:%M:%S") if e.get("event_time") else None,
            "similarity": round(float(score), 4),
            "event_id": e.get("event_id"),
        })
    return out


def _as_index(blacklist) -> dict:
    if isinstance(blacklist, dict):
        return blacklist
    idx: dict = {}
    for e in blacklist:  # список ожидается «новые первыми»: оставляем самое свежее
        idx.setdefault(normalize_plate(e["plate"]), e)
    return idx


def check_plate(plate: str, blacklist, excluded, confidence=None, threshold: float = 0.80) -> dict:
    """Возвращает {"status", "plate", "match": {...}|None}.

    blacklist — список записей или словарь {plate: запись}; excluded — набор номеров.
    """
    plate = normalize_plate(plate)
    excluded = {normalize_plate(x) for x in excluded}
    if plate in excluded:
        return {"status": "green", "plate": plate, "match": None}
    index = {k: v for k, v in _as_index(blacklist).items() if k not in excluded}
    exact = index.get(plate)
    if exact:
        return {"status": "red", "plate": plate, "match": _match(exact, 1.0, [])}
    if is_dirty(plate, confidence):
        cands = fuzzy_match(plate, index, threshold)
        if cands:
            top = cands[0]
            return {"status": "yellow", "plate": plate,
                    "match": _match(index[top["plate"]], top["similarity"], cands)}
    return {"status": "green", "plate": plate, "match": None}


def _match(entry: dict, similarity: float, candidates: list) -> dict:
    t = entry.get("event_time")
    return {
        "matched_plate": normalize_plate(entry["plate"]),
        "matched_camera": entry.get("camera_id"),
        "matched_time": t.strftime("%Y-%m-%dT%H:%M:%S") if t else None,
        "similarity": similarity,
        "event_id": entry.get("event_id"),
        "candidates": candidates,
    }
