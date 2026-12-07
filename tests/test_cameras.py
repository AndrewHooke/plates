import json

import pytest

from app.cameras import CameraConfigError, load_cameras, parse_cameras


def write(tmp_path, data):
    p = tmp_path / "c.json"
    p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return p


def test_missing_and_empty_file(tmp_path):
    assert load_cameras(tmp_path / "nope.json") == []
    assert load_cameras(write(tmp_path, "  \n")) == []
    assert load_cameras(write(tmp_path, {"cameras": []})) == []


def test_defaults_and_fields(tmp_path):
    cams = load_cameras(write(tmp_path, {"cameras": [
        {"id": "C1", "host": "10.0.0.1"},
        {"id": "C2", "name": "Двор", "host": "10.0.0.2", "port": 8080, "user": "u", "password": "p",
         "enabled": False}]}))
    c1, c2 = cams
    assert (c1.port, c1.enabled, c1.name, c1.user, c1.password) == (80, True, "C1", "admin", "")
    assert (c2.port, c2.enabled, c2.name, c2.address) == (8080, False, "Двор", "10.0.0.2:8080")
    assert "password" not in c2.public() and c2.public()["host"] == "10.0.0.2"


@pytest.mark.parametrize("data,msg", [
    ({"cameras": [{"host": "h"}]}, "id"),
    ({"cameras": [{"id": "A"}]}, "host"),
    ({"cameras": [{"id": "A", "host": "h"}, {"id": "A", "host": "g"}]}, "повторяющийся"),
    ({"cameras": [{"id": "A", "host": "h", "port": "80"}]}, "port"),
    ({"cameras": [{"id": "A", "host": "h", "port": 70000}]}, "port"),
    ({"cameras": [{"id": "A", "host": "h", "enabled": "yes"}]}, "enabled"),
    ({"cameras": ["A"]}, "объект"),
    ({"cameras": {}}, "cameras"),
    ([], "cameras"),
])
def test_validation(data, msg):
    with pytest.raises(CameraConfigError, match=msg):
        parse_cameras(data)


def test_bad_json(tmp_path):
    with pytest.raises(CameraConfigError, match="JSON"):
        load_cameras(write(tmp_path, "{oops"))


def test_example_file_is_valid():
    cams = load_cameras("cameras.example.json")
    assert len(cams) == 2 and all(c.password == "" for c in cams)


def test_api_cameras_only_configured(client, rec):
    rec.add("A111AA77", "A1")
    rec.add("A112AA77", "A1")
    rec.add("A999AA77", "GHOST")  # камеры нет в конфиге
    cams = client.get("/api/cameras?days=5").json()
    assert [c["id"] for c in cams] == ["A1", "A2", "B1", "B2"]
    a1 = cams[0]
    assert a1["events_count"] == 2 and a1["name"] == "Зона А" and a1["host"] == "10.0.0.1"
    assert a1["last_seen"] and cams[1]["events_count"] == 0 and cams[1]["last_seen"] is None
    assert all(set(c) == {"id", "name", "host", "type", "last_seen", "events_count"} for c in cams)
    assert "secret" not in json.dumps(cams)
    assert client.get("/api/config").json()["cameras_configured"] == 4


def test_session_rejects_unknown_camera(client):
    r = client.post("/api/session", json={"cameras_a": ["A1"], "cameras_b": ["NOPE"], "lookback_minutes": 5})
    assert r.status_code == 422 and "NOPE" in r.json()["detail"]
    assert client.get("/api/session/current").status_code == 404


def test_unconfigured_events_hidden(client, rec, session):
    rec.add("A123BC197", "A1")
    rec.add("A123BC197", "GHOST")
    rec.add("K777KK77", "B1")
    rec.add("K888KK77", "GHOST")
    bl = client.get("/api/blacklist").json()
    assert [e["camera_id"] for e in bl] == ["A1"]
    h = client.get("/api/events/history").json()
    assert [e["camera_id"] for e in h] == ["B1"]
    assert all(e["camera_id"] != "GHOST" for e in client.get("/api/events/latest?since=2000-01-01T00:00:00").json())


def test_empty_config(client, rec, tmp_path, monkeypatch):
    (tmp_path / "cameras.json").unlink()
    monkeypatch.setenv("LOCAL_DB_PATH", str(tmp_path / "fresh.db"))  # чистая БД: сидировать нечем
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        c.post("/api/auth/setup", json={"username": "admin", "password": "secret1"})
        assert c.get("/api/cameras").json() == []
        assert c.get("/api/config").json()["cameras_configured"] == 0
        assert c.post("/api/session", json={"cameras_a": ["A1"], "cameras_b": ["B1"],
                                            "lookback_minutes": 5}).status_code == 422


def test_bad_config_stops_startup(client, tmp_path, monkeypatch):
    (tmp_path / "cameras.json").write_text('{"cameras":[{"id":"X"}]}')
    monkeypatch.setenv("LOCAL_DB_PATH", str(tmp_path / "fresh.db"))  # флаг сидирования ещё не стоит
    from fastapi.testclient import TestClient
    from app.main import app
    with pytest.raises(CameraConfigError, match="host"):
        with TestClient(app):
            pass
