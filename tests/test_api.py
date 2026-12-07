import sqlite3
from datetime import datetime, timedelta

from conftest import fmt


def test_config_and_health(client, rec):
    c = client.get("/api/config").json()
    assert c["max_lookback_minutes"] == 28800 and c["expiry_days"] == 20
    assert client.get("/api/health").json() == {"ok": True, "db": True}


def test_cameras(client, rec):
    rec.add("A111AA77", "A1")
    rec.add("A112AA77", "A1")
    rec.add("A113AA77", "B1")
    cams = {x["id"]: x for x in client.get("/api/cameras?days=5").json()}
    assert cams["A1"]["events_count"] == 2 and cams["A1"]["name"] == "Зона А"


def test_no_session_409(client, rec):
    for m, u in [("get", "/api/blacklist"), ("get", "/api/events/history"),
                 ("get", "/api/events/latest?since=2025-01-01T00:00:00")]:
        assert getattr(client, m)(u).status_code == 409
    assert client.post("/api/check", json={"plate": "A123BC197"}).status_code == 409
    assert client.get("/api/session/current").status_code == 404


def test_session_validation(client):
    base = {"cameras_a": ["A"], "cameras_b": ["B"], "lookback_minutes": 10}
    assert client.post("/api/session", json={**base, "cameras_a": [], "cameras_b": []}).status_code == 422
    assert client.post("/api/session", json={**base, "cameras_b": ["A"]}).status_code == 422
    assert client.post("/api/session", json={**base, "lookback_minutes": 28801}).status_code == 422


def test_session_lifecycle(client, session):
    cur = client.get("/api/session/current").json()
    assert cur["cameras_a"] == ["A1", "A2"] and cur["active"]
    assert client.delete("/api/session").json() == {"status": "stopped"}
    assert client.get("/api/session/current").status_code == 404


def test_blacklist_window_and_dedupe(client, rec, session):
    rec.add("A123BC197", "A1", ago_min=30)
    new = rec.add("а123вс197", "A2", ago_min=5)  # латиница, дубль — свежее
    rec.add("B456KM797", "A1", ago_min=120)  # вне lookback=60
    rec.add("E777KX77", "B1", ago_min=5)  # камера Б
    bl = client.get("/api/blacklist").json()
    assert [b["plate"] for b in bl] == ["A123BC197"]
    assert bl[0]["event_id"] == new and bl[0]["camera_id"] == "A2" and bl[0]["days_remaining"] == 20


def test_20_day_ceiling(client, rec):
    client.post("/api/session", json={"cameras_a": ["A1"], "cameras_b": ["B1"],
                                      "lookback_minutes": 28800})
    rec.add("A111AA77", "A1", ago_min=19 * 1440)
    rec.add("A222AA77", "A1", ago_min=21 * 1440)
    bl = client.get("/api/blacklist").json()
    assert [b["plate"] for b in bl] == ["A111AA77"] and bl[0]["days_remaining"] == 1


def test_ceiling_applies_with_db_beyond(rec):
    from app import service
    now = datetime.now()
    s = {"lookback_minutes": 10 ** 6}
    assert service.blacklist_since(s, now) == now - timedelta(days=20)


def test_exclude_restore(client, rec, session):
    rec.add("A123BC197", "A1")
    assert client.post("/api/blacklist/exclude", json={"plate": "a123bc 197"}).json()["plate"] == "A123BC197"
    assert client.get("/api/blacklist").json() == []
    ex = client.get("/api/blacklist/excluded").json()
    assert ex[0]["plate"] == "A123BC197" and ex[0]["camera_id"] == "A1"
    # исключённый номер на камере Б -> green
    rec.add("A123BC197", "B1")
    h = client.get("/api/events/history").json()
    assert h[0]["status"] == "green"
    assert client.delete("/api/blacklist/exclude/А123ВС197").status_code == 200
    assert len(client.get("/api/blacklist").json()) == 1
    assert client.post("/api/check", json={"plate": "A123BC197"}).json()["status"] == "red"
    assert client.delete("/api/blacklist/exclude/А123ВС197").status_code == 404


def test_history_statuses_limit_and_journal(client, rec, session, monkeypatch):
    rec.add("A123BC197", "A1", ago_min=10)
    rec.add("A123BC197", "B1", ago_min=4, conf=0.99)  # red
    rec.add("A123BC19?", "B1", ago_min=3, conf=0.4)  # yellow
    rec.add("K999KK99", "B1", ago_min=2, conf=0.99)  # green
    rec.add("K998KK99", "B1", ago_min=3 * 1440)  # 3 дня назад — тоже в истории
    h = client.get("/api/events/history").json()
    assert [e["status"] for e in h] == ["green", "yellow", "red", "green"]  # новые сверху
    y = h[1]
    assert y["match"]["matched_plate"] == "A123BC197" and y["match"]["candidates"] and not y["resolved"]
    assert len(client.get("/api/events/history?limit=3").json()) == 3
    assert len(client.get("/api/events/history?limit=3&offset=3").json()) == 1
    # повтор не плодит записи журнала
    client.get("/api/events/history")
    assert len(client.get("/api/events?camera_id=B1").json()) == 4
    assert client.get("/api/events?camera_id=ZZ").json() == []
    monkeypatch.setenv("HISTORY_LIMIT", "2")
    assert len(client.get("/api/events/latest?since=2000-01-01T00:00:00").json()) == 2


def test_session_single_role(client, rec):
    rec.add("A123BC197", "A1", ago_min=10)
    # только Б: проверка по старым событиям зоны А (камера A1 ранее была в А)
    assert client.post("/api/session", json={"cameras_a": ["A1"], "cameras_b": [], "lookback_minutes": 60}).status_code == 200
    assert client.get("/api/events/history").json() == []
    assert len(client.get("/api/blacklist").json()) == 1
    assert client.post("/api/session", json={"cameras_a": [], "cameras_b": ["B1"], "lookback_minutes": 60}).status_code == 200
    assert len(client.get("/api/blacklist").json()) == 1


def test_latest_since(client, rec, session):
    rec.add("K111KK99", "B1", ago_min=30, conf=0.9)
    rec.add("K222KK99", "B1", ago_min=1, conf=0.9)
    since = (datetime.now() - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S")
    r = client.get("/api/events/latest", params={"since": since}).json()
    assert [e["plate"] for e in r] == ["K222KK99"]
    assert r[0]["time"].count("T") == 1


def test_resolve(client, rec, session):
    rec.add("A123BC197", "A1", ago_min=10)
    rec.add("A123BC19?", "B1", ago_min=3, conf=0.4)
    rec.add("K999KK99", "B1", ago_min=2, conf=0.99)
    h = client.get("/api/events/history").json()
    green, yellow = h[0], h[1]
    assert client.patch(f"/api/events/{green['id']}/resolve", json={"verdict": "red"}).status_code == 409
    assert client.patch(f"/api/events/{yellow['id']}/resolve", json={"verdict": "x"}).status_code == 422
    assert client.patch("/api/events/9999/resolve", json={"verdict": "red"}).status_code == 404
    r = client.patch(f"/api/events/{yellow['id']}/resolve", json={"verdict": "red"},
                     headers={"X-Operator": "ivan"})
    assert r.status_code == 200
    ev = r.json()
    assert ev["status"] == "red" and ev["reviewed_by"] == "ivan" and ev["resolved"]
    assert client.patch(f"/api/events/{yellow['id']}/resolve", json={"verdict": "green"}).status_code == 409
    # статус сохраняется при повторной загрузке истории
    again = client.get("/api/events/history").json()
    assert again[1]["status"] == "red"


def test_check_manual(client, rec, session):
    rec.add("B456KM797", "A1", ago_min=5, pic="x_0.jpg")
    r = client.post("/api/check", json={"plate": "b456km797", "source_camera": "B1"}).json()
    assert r["status"] == "red" and r["matched_camera"] == "A1" and r["similarity"] == 1.0
    assert r["photo_urls"]
    r = client.post("/api/check", json={"plate": "B456KM79?"}).json()  # '?' -> грязный
    assert r["status"] == "yellow" and r["candidates"][0]["plate"] == "B456KM797"
    assert client.post("/api/check", json={"plate": "H000HH00"}).json()["status"] == "green"
    j = client.get("/api/events").json()
    assert len(j) == 3 and all(e["manual"] for e in j)
    assert client.post("/api/check", json={"plate": ""}).status_code == 422


def _empty_env(tmp_path, monkeypatch, db_url):
    monkeypatch.setenv("RECOGNITION_DB_URL", db_url)
    monkeypatch.setenv("LOCAL_DB_PATH", str(tmp_path / "l.db"))
    monkeypatch.setenv("PHOTO_DIR", str(tmp_path / "photos"))
    (tmp_path / "cams.json").write_text('{"cameras":[{"id":"A","host":"h"},{"id":"B","host":"g"}]}')
    monkeypatch.setenv("CAMERAS_FILE", str(tmp_path / "cams.json"))


def test_missing_db_file_initialized_and_empty_system_works(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    for k, v in {"DB_TABLE": "events", "COL_ID": "id", "COL_PLATE": "plate", "COL_TIME": "event_time",
                 "COL_CAMERA": "camera_id", "COL_PHOTO": "photo", "COL_CONFIDENCE": "confidence"}.items():
        monkeypatch.setenv(k, v)
    path = tmp_path / "newdir" / "recognition.db"
    _empty_env(tmp_path, monkeypatch, f"sqlite:///{path}")
    with TestClient(app) as c:
        c.post("/api/auth/setup", json={"username": "admin", "password": "secret1"})
        assert path.exists()  # пустая схема создана при старте
        assert c.get("/api/health").json() == {"ok": True, "db": True}
        assert [(x["id"], x["events_count"]) for x in c.get("/api/cameras").json()] == [("A", 0), ("B", 0)]
        r = c.post("/api/session", json={"cameras_a": ["A"], "cameras_b": ["B"], "lookback_minutes": 5})
        assert r.status_code == 200
        assert c.get("/api/events/history").json() == []
        assert c.get("/api/events/latest?since=2000-01-01T00:00:00").json() == []
        assert c.get("/api/blacklist").json() == []
        chk = c.post("/api/check", json={"plate": "A123BC197"})
        assert chk.status_code == 200 and chk.json()["status"] == "green"
    # ingest поверх созданной бэкендом схемы не конфликтует
    import ingest
    conn = ingest.open_db(f"sqlite:///{path}")
    ingest.insert_row(conn, ingest.event_to_row({"plate": "A1", "stamp": "s"}, "A"))
    conn.close()


def test_missing_db_file_created_lazily(tmp_path, monkeypatch):
    from app import db
    path = tmp_path / "x" / "r.db"
    _empty_env(tmp_path, monkeypatch, f"sqlite:///{path}")
    assert db.ping() and path.exists()


def test_unavailable_db_still_503(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    # битый файл
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a sqlite database" * 100)
    _empty_env(tmp_path, monkeypatch, f"sqlite:///{bad}")
    with TestClient(app) as c:
        c.post("/api/auth/setup", json={"username": "admin", "password": "secret1"})
        assert c.get("/api/health").json() == {"ok": False, "db": False}
        assert c.get("/api/cameras").status_code == 503
        c.post("/api/session", json={"cameras_a": ["A"], "cameras_b": ["B"], "lookback_minutes": 5})
        r = c.get("/api/blacklist")
        assert r.status_code == 503 and r.json()["detail"]
    # путь нельзя создать (родитель — обычный файл)
    _empty_env(tmp_path, monkeypatch, f"sqlite:///{bad}/sub/r.db")
    with TestClient(app) as c:
        c.post("/api/auth/login", json={"username": "admin", "password": "secret1"})
        assert c.get("/api/health").json() == {"ok": False, "db": False}
        assert c.get("/api/cameras").status_code == 503


def test_non_sqlite_url_not_created(tmp_path, monkeypatch):
    from app import db
    _empty_env(tmp_path, monkeypatch, "postgresql://u:p@127.0.0.1:1/none")
    assert db.init_events_db() is False


def test_cleanup(client, rec):
    from app import local
    old = (datetime.now() - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")
    local.exclude("A111AA77")
    local.journal_add("A111AA77", "B1", datetime.now(), "green", None, None)
    with local.conn() as c:
        c.execute("UPDATE excluded SET excluded_at=?", (old,))
        c.execute("UPDATE journal SET created_at=?", (old,))
    assert local.cleanup() == {"excluded": 1, "journal": 1}


def test_photos(client, rec, tmp_path):
    (tmp_path / "photos" / "s_0.jpg").write_bytes(b"\xff\xd8JPG0")
    (tmp_path / "photos" / "s_1.jpg").write_bytes(b"\xff\xd8JPG1")
    e = rec.add("A123BC197", "A1", pic="s_0.jpg")
    assert client.get(f"/api/photo/{e}").json() == {"url": f"/api/photo/{e}/image?n=0"}
    assert client.get(f"/api/photo/{e}/image").content == b"\xff\xd8JPG0"
    assert client.get(f"/api/photo/{e}/image?n=1").content == b"\xff\xd8JPG1"
    assert client.get(f"/api/photo/{e}/image?n=2").status_code == 404
    assert client.get("/api/photo/9999/image").status_code == 404
    b = rec.add("А1", "A1", pic=b"\x89PNGdata")
    d = client.get(f"/api/photo/{b}").json()
    assert d["mime"] == "image/png" and d["base64"]
    assert client.get(f"/api/photo/{b}/image").content == b"\x89PNGdata"
    u = rec.add("А2", "A1", pic="http://cam/x.jpg")
    assert client.get(f"/api/photo/{u}").json() == {"url": "http://cam/x.jpg"}


def test_photo_path_traversal(client, rec, tmp_path):
    for evil in ["../secret.txt", "../../etc/passwd", str(tmp_path / "secret.txt"), "..", "a/../../secret.txt"]:
        e = rec.add("A123BC197", "A1", pic=evil)
        assert client.get(f"/api/photo/{e}/image").status_code == 404, evil


def test_watch_lists_without_session(client, rec):
    """Режим «Списки камер» работает без сессии и без ролей А/Б."""
    rec.add("A111AA77", "A1", 5)
    rec.add("B222BB77", "A1", 4)
    rec.add("X999XX99", "OLD-CAM", 3)  # камеры нет в cameras.json -> архив
    assert client.get("/api/session/current").status_code == 404

    r = client.get("/api/watch/cameras").json()
    assert [c["id"] for c in r["active"]] == ["A1", "A2", "B1", "B2"]
    assert [c["id"] for c in r["archived"]] == ["OLD-CAM"]

    r = client.put("/api/watch/A1/list", json={"plates": ["a 111 aa 77", "A111AA77", ""]})
    assert r.json()["plates"] == ["A111AA77"]
    ev = client.get("/api/watch/A1/events").json()
    assert {e["plate"]: e["in_list"] for e in ev["items"]} == {"A111AA77": True, "B222BB77": False}

    # список архивной камеры тоже редактируется, события доступны
    assert client.put("/api/watch/OLD-CAM/list", json={"plates": ["X999XX99"]}).status_code == 200
    ev = client.get("/api/watch/OLD-CAM/events").json()
    assert [e["in_list"] for e in ev["items"]] == [True]
    assert client.get("/api/watch/NOPE/list").status_code == 404
    # списки разных камер независимы
    assert client.get("/api/watch/A2/list").json()["plates"] == []
    counts = {c["id"]: c["list_count"] for c in client.get("/api/watch/cameras").json()["active"]}
    assert counts["A1"] == 1


def test_group_fixed_at_recognition_time(client, rec):
    """Камера переехала А -> Б: её старые записи остаются в группе А, новые идут в Б."""
    import time
    rec.add("A111AA77", "A1", ago_min=10)
    assert client.post("/api/session", json={"cameras_a": ["A1"], "cameras_b": ["B1"], "lookback_minutes": 60}).status_code == 200
    assert [e["plate"] for e in client.get("/api/blacklist").json()] == ["A111AA77"]
    time.sleep(1.1)
    assert client.post("/api/session", json={"cameras_a": ["A2"], "cameras_b": ["A1"], "lookback_minutes": 60}).status_code == 200
    time.sleep(1.1)
    rec.add("C333CC77", "A1", ago_min=0)  # после переезда: это уже запись группы Б
    assert [e["plate"] for e in client.get("/api/blacklist").json()] == ["A111AA77"]
    assert [e["plate"] for e in client.get("/api/events/history").json()] == ["C333CC77"]


def test_monitor_events_carry_photo_url(client, rec, session):
    i = rec.add("K111KK99", "B1", ago_min=1, conf=0.9, pic="x_0.jpg")
    rec.add("K222KK99", "B1", ago_min=2, conf=0.9)
    h = {e["plate"]: e for e in client.get("/api/events/history").json()}
    assert h["K111KK99"]["photo_url"] == f"/api/photo/{i}/image?n=0"
    assert h["K222KK99"]["photo_url"] is None
    again = {e["plate"]: e for e in client.get("/api/events/history").json()}  # из журнала
    assert again["K111KK99"]["photo_url"] == f"/api/photo/{i}/image?n=0"
