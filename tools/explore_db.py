#!/usr/bin/env python3
"""Разведка схемы БД распознавания (Блок 1 ТЗ). Только чтение.

    python tools/explore_db.py sqlite:///data/recognition.db
    python tools/explore_db.py postgresql+psycopg2://ro_user:pass@host/db

Печатает: таблицы, колонки/типы, число строк, индексы, кандидатов на plate/time/camera/photo/confidence,
формат ГРЗ, объём за 1-5 дней, способ хранения фото и готовый блок env-маппинга.
"""
import re
import sys
from datetime import datetime, timedelta

from sqlalchemy import create_engine, inspect, text

NAMES = {
    "plate": ["plate", "grz", "license", "number", "num", "reg", "nomer", "гру", "номер"],
    "time": ["time", "timestamp", "date", "created", "ts", "datetime"],
    "camera": ["camera", "cam", "channel", "device", "source"],
    "photo": ["photo", "image", "img", "picture", "pic", "snapshot", "file", "path", "url", "blob"],
    "confidence": ["conf", "score", "quality", "accuracy", "probab", "reliab"],
}
PLATE_RE = re.compile(r"^[A-Za-zА-Яа-я]\s?\d{3}\s?[A-Za-zА-Яа-я_?]{2}\s?\d{2,3}$")
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")


def q(conn, sql, **kw):
    return conn.execute(text(sql), kw)


def score_name(col, kind):
    n = col.lower()
    return sum(1 for k in NAMES[kind] if k in n)


def sample(conn, tbl, col, n=200):
    try:
        return [r[0] for r in q(conn, f'SELECT "{col}" FROM "{tbl}" WHERE "{col}" IS NOT NULL LIMIT {n}')]
    except Exception:
        return []


def classify_plate(v):
    s = str(v)
    cyr = bool(re.search("[А-Яа-я]", s))
    lat = bool(re.search("[A-Za-z]", s))
    return ("смешанный" if cyr and lat else "кириллица" if cyr else "латиница" if lat else "без букв"), \
        (" " in s), ("_" in s or "?" in s)


def content_scores(vals):
    """доли значений, похожих на номер / время / URL / путь / бинарь."""
    if not vals:
        return {}
    n = len(vals)
    sv = [v for v in vals if isinstance(v, str)]
    return {
        "plate": sum(1 for v in sv if PLATE_RE.match(v.strip())) / n,
        "time": sum(1 for v in vals if isinstance(v, datetime) or (isinstance(v, str) and TIME_RE.match(v))) / n,
        "url": sum(1 for v in sv if re.match(r"^https?://", v)) / n,
        "path": sum(1 for v in sv if re.search(r"\.(jpe?g|png|bmp)$", v, re.I)) / n,
        "blob": sum(1 for v in vals if isinstance(v, (bytes, bytearray, memoryview))) / n,
    }


def main(url):
    eng = create_engine(url)
    insp = inspect(eng)
    tables = insp.get_table_names()
    print(f"== БД: {eng.url.render_as_string(hide_password=True)}  (диалект {eng.dialect.name})")
    print(f"== Таблицы ({len(tables)}): {', '.join(tables)}\n")
    best = None
    with eng.connect() as conn:
        for t in tables:
            cols = insp.get_columns(t)
            try:
                cnt = q(conn, f'SELECT COUNT(*) FROM "{t}"').scalar()
            except Exception as e:
                cnt = f"? ({e.__class__.__name__})"
            print(f"--- {t}: {cnt} строк")
            idx = insp.get_indexes(t)
            pk = insp.get_pk_constraint(t).get("constrained_columns", [])
            for c in cols:
                print(f"    {c['name']:<20} {str(c['type']):<18} {'NULL' if c.get('nullable', True) else 'NOT NULL'}"
                      f"{'  PK' if c['name'] in pk else ''}")
            for i in idx:
                print(f"    индекс {i['name']}: {', '.join(map(str, i['column_names']))}"
                      f"{' (unique)' if i.get('unique') else ''}")
            # кандидаты
            cand = {k: [] for k in NAMES}
            for c in cols:
                vals = sample(conn, t, c["name"]) if isinstance(cnt, int) and cnt else []
                cs = content_scores(vals)
                ctype = str(c["type"]).upper()
                for k in NAMES:
                    s = score_name(c["name"], k) * 2
                    if k == "plate":
                        s += 5 * cs.get("plate", 0)
                    if k == "time":
                        s += 5 * cs.get("time", 0) + (2 if any(x in ctype for x in ("DATE", "TIME")) else 0)
                    if k == "photo":
                        s += 5 * max(cs.get("url", 0), cs.get("path", 0), cs.get("blob", 0)) + (
                            2 if "BLOB" in ctype or "BYTEA" in ctype else 0)
                    if k == "confidence":
                        s += 2 if any(x in ctype for x in ("REAL", "FLOAT", "NUMERIC", "DOUBLE")) and score_name(c["name"], k) else 0
                    if s >= 2:
                        cand[k].append((s - (1 if re.search(r"raw|orig", c["name"], re.I) else 0) - len(c["name"]) / 1000, c["name"]))
            for k in cand:
                cand[k] = [n for _, n in sorted(cand[k], reverse=True)]
            print("    кандидаты: " + "; ".join(f"{k}={v[:3] or '-'}" for k, v in cand.items()))
            total = cand["plate"][:1] and cand["time"][:1]
            if total and isinstance(cnt, int) and (best is None or cand_rank(cand) > best[0]):
                best = (cand_rank(cand), t, cand, cols, cnt, idx, pk)
            print()
        if not best:
            print("Не удалось определить таблицу событий — задайте маппинг вручную.")
            return
        _, t, cand, cols, cnt, idx, pk = best
        report(conn, eng, t, cand, cols, cnt, idx, pk)


def cand_rank(c):
    return sum(1 for k in ("plate", "time", "camera", "photo") if c[k])


def report(conn, eng, t, cand, cols, cnt, idx, pk):
    plate = cand["plate"][0]
    tcol = cand["time"][0]
    cam = cand["camera"][0] if cand["camera"] else None
    photo = cand["photo"][0] if cand["photo"] else None
    conf = cand["confidence"][0] if cand["confidence"] else None
    idc = pk[0] if pk else None
    print(f"=== Таблица событий (предположительно): {t}  [{cnt} строк]")

    vals = sample(conn, t, plate, 500)
    kinds, spaces, dirty = {}, 0, 0
    for v in vals:
        k, sp, d = classify_plate(v)
        kinds[k] = kinds.get(k, 0) + 1
        spaces += sp
        dirty += d
    print(f"Формат ГРЗ ({len(vals)} образцов): {kinds}; с пробелами: {spaces}; с '_'/'?': {dirty}")
    print(f"  примеры: {vals[:5]}")

    tv = sample(conn, t, tcol, 5)
    print(f"Время ({tcol}): примеры {tv[:2]}, тип {next(str(c['type']) for c in cols if c['name'] == tcol)}")
    try:
        mx = q(conn, f'SELECT MAX("{tcol}") FROM "{t}"').scalar()
        mn = q(conn, f'SELECT MIN("{tcol}") FROM "{t}"').scalar()
        print(f"  диапазон: {mn} .. {mx}")
        for d in (1, 2, 3, 5):
            base = mx if isinstance(mx, datetime) else None
            if base is None:
                try:
                    base = datetime.fromisoformat(str(mx))
                except Exception:
                    base = datetime.now()
            frm = base - timedelta(days=d)
            frm = frm if eng.dialect.name != "sqlite" else frm.strftime("%Y-%m-%d %H:%M:%S")
            n = q(conn, f'SELECT COUNT(*) FROM "{t}" WHERE "{tcol}" >= :f', f=frm).scalar()
            print(f"  за {d} дн. до последнего события: {n}")
    except Exception as e:
        print(f"  не удалось посчитать объём: {e}")

    indexed = {c for i in idx for c in i["column_names"][:1]} | set(pk)
    print(f"Индекс по времени: {'да' if tcol in indexed else 'НЕТ'}; "
          f"по камере: {'да' if cam and cam in indexed else 'НЕТ' if cam else 'нет колонки'}")

    pk_kind = "нет колонки фото"
    if photo:
        s = content_scores(sample(conn, t, photo, 100))
        pk_kind = ("BLOB" if s.get("blob", 0) > .5 else "URL" if s.get("url", 0) > .5
                   else "путь/имя файла" if s.get("path", 0) > .5 else "не определено (все NULL?)")
    print(f"Фото ({photo}): {pk_kind}")
    print(f"Confidence: {conf or 'колонки нет'}")
    if conf:
        r = q(conn, f'SELECT MIN("{conf}"), MAX("{conf}") FROM "{t}"').fetchone()
        print(f"  диапазон {r[0]} .. {r[1]}" + ("  (>1 — шкала 0..100, бэкенд делит на 100)" if r[1] and r[1] > 1 else ""))
    if cam:
        r = q(conn, f'SELECT "{cam}", COUNT(*) FROM "{t}" GROUP BY "{cam}" ORDER BY 2 DESC LIMIT 10').fetchall()
        print(f"Камеры ({cam}): {[tuple(x) for x in r]}")

    print("\n# --- готовый блок env-маппинга ---")
    print(f"RECOGNITION_DB_URL=<тот же URL, что передан в explore_db>")
    print(f"DB_TABLE={t}\nCOL_ID={idc or '<id>'}\nCOL_PLATE={plate}\nCOL_TIME={tcol}\n"
          f"COL_CAMERA={cam or '<camera>'}\nCOL_PHOTO={photo or ''}\nCOL_CONFIDENCE={conf or ''}\nCOL_CAMERA_NAME=")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
