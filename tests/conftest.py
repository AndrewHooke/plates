import json
import sqlite3
from datetime import datetime, timedelta

import os

import pytest
from fastapi.testclient import TestClient

# нестандартный маппинг колонок — проверяем, что он реально используется
ENV = {"DB_TABLE": "plate_events", "COL_ID": "pk", "COL_PLATE": "grz", "COL_TIME": "ts",
       "COL_CAMERA": "cam", "COL_PHOTO": "pic", "COL_CONFIDENCE": "conf",
       "FUZZY_THRESHOLD": "0.80", "HISTORY_LIMIT": "1000"}

os.environ["INGEST_AUTOSTART"] = "0"  # тесты не запускают приём с реальных камер


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class Rec:
    def __init__(self, path):
        self.path = path
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE plate_events(pk INTEGER PRIMARY KEY, grz TEXT, ts TEXT, cam TEXT, "
                  "pic, conf REAL)")
        c.commit()
        c.close()

    def add(self, plate, cam, ago_min=1, conf=None, pic=None):
        c = sqlite3.connect(self.path)
        cur = c.execute("INSERT INTO plate_events(grz,ts,cam,pic,conf) VALUES (?,?,?,?,?)",
                        (plate, fmt(datetime.now() - timedelta(minutes=ago_min)), cam, pic, conf))
        c.commit()
        i = cur.lastrowid
        c.close()
        return i


@pytest.fixture
def rec(tmp_path, monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("RECOGNITION_DB_URL", f"sqlite:///{tmp_path}/rec.db")
    monkeypatch.setenv("LOCAL_DB_PATH", str(tmp_path / "local.db"))
    monkeypatch.setenv("PHOTO_DIR", str(tmp_path / "photos"))
    cams = [{"id": i, "name": "Зона А" if i == "A1" else i, "host": f"10.0.0.{n}", "password": "secret"}
            for n, i in enumerate(["A1", "A2", "B1", "B2"], 1)]
    (tmp_path / "cameras.json").write_text(json.dumps({"cameras": cams}), encoding="utf-8")
    monkeypatch.setenv("CAMERAS_FILE", str(tmp_path / "cameras.json"))
    (tmp_path / "photos").mkdir()
    (tmp_path / "secret.txt").write_text("secret")
    return Rec(tmp_path / "rec.db")


ADMIN = {"username": "admin", "password": "secret1"}


def new_app():
    from app import auth
    auth.reset_limiter()
    return __import__("app.main", fromlist=["app"]).app


@pytest.fixture
def anon_client(rec):
    """Клиент без входа (setup не пройден — пользователей ещё нет)."""
    with TestClient(new_app()) as c:
        yield c


@pytest.fixture
def client(anon_client):
    """Администратор admin/secret1: setup пройден, cookie сессии стоит."""
    r = anon_client.post("/api/auth/setup", json=ADMIN)
    assert r.status_code == 200
    return anon_client


@pytest.fixture
def user_client(client):
    """Простой пользователь (создан админом) в отдельном клиенте; admin-клиент — `client`."""
    r = client.post("/api/admin/users", json={"username": "ivan", "password": "ivan-pass", "role": "user"})
    assert r.status_code == 200
    with TestClient(client.app) as c:
        assert c.post("/api/auth/login", json={"username": "ivan", "password": "ivan-pass"}).status_code == 200
        yield c


@pytest.fixture
def session(client):
    r = client.post("/api/session", json={"cameras_a": ["A1", "A2"], "cameras_b": ["B1"],
                                          "lookback_minutes": 60})
    assert r.status_code == 200
    return r.json()
