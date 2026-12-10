"""Камеры типа dahua: разбор конфига, админ-API, запуск супервизором и приём событий."""
import json

import pytest

import dahua_listener
import ingest
from app import cameras


DAHUA = {"name": "Ворота DAHUA", "type": "dahua", "host": "31.173.97.42", "port": 8081,
         "user": "admin", "password": "pw-dahua"}


# ---------- конфиг камер ----------
def test_dahua_parsed_from_file(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"cameras": [{"id": "D1", "host": "10.0.0.9", "port": 8081,
                                          "type": "dahua", "user": "admin", "password": "p"}]}),
                 encoding="utf-8")
    (d,) = cameras.load_cameras(p)
    assert (d.type, d.port, d.address, d.ff_camera_id) == ("dahua", 8081, "10.0.0.9:8081", None)


def test_unknown_type_rejected(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"cameras": [{"id": "X", "host": "h", "type": "hikvision"}]}), encoding="utf-8")
    with pytest.raises(cameras.CameraConfigError, match="dahua"):
        cameras.load_cameras(p)


# ---------- админ-API ----------
def test_dahua_camera_crud(client):
    r = client.post("/api/admin/cameras", json=DAHUA)
    assert r.status_code == 200
    cam = r.json()
    assert cam == {"id": "Ворота DAHUA", "name": "Ворота DAHUA", "type": "dahua",
                   "host": "31.173.97.42", "port": 8081, "user": "admin",
                   "has_password": True, "ff_camera_id": None, "enabled": True}
    assert "pw-dahua" not in json.dumps(client.get("/api/admin/cameras").json())
    assert [c.type for c in cameras.configured() if c.id == "Ворота DAHUA"] == ["dahua"]

    # правка: пустой пароль оставляет прежний
    r = client.put("/api/admin/cameras/Ворота DAHUA", json={"host": "10.2.2.2", "password": ""})
    assert r.status_code == 200 and r.json()["host"] == "10.2.2.2"
    assert client.put("/api/admin/cameras/Ворота DAHUA", json={"type": "iflow"}).status_code == 422
    assert client.delete("/api/admin/cameras/Ворота DAHUA").json() == {"deleted": True}


def test_dahua_requires_password_on_create(client):
    body = {k: v for k, v in DAHUA.items() if k != "password"}
    assert client.post("/api/admin/cameras", json=body).status_code == 422


def test_dahua_shown_in_watch_list(client):
    assert client.post("/api/admin/cameras", json=DAHUA).status_code == 200
    w = client.get("/api/watch/cameras").json()
    assert "Ворота DAHUA" in [c["id"] for c in w["active"]]


# ---------- супервизор ----------
def test_dahua_is_polled_findface_is_not():
    cams = [
        cameras.Camera(id="D1", name="D1", host="h", type="dahua"),
        cameras.Camera(id="I1", name="I1", host="h", type="iflow"),
        cameras.Camera(id="F1", name="F1", host="h", type="findface", ff_camera_id=1),
        cameras.Camera(id="D2", name="D2", host="h", type="dahua", enabled=False),
    ]
    assert sorted(ingest._desired(cams)) == ["D1", "I1"]  # выключенная и findface — не опрашиваются


def test_child_env_per_type():
    d = ingest.child_env(cameras.Camera(id="D1", name="D1", host="10.0.0.9", port=8081,
                                        type="dahua", user="admin", password="p"), base={})
    assert (d["DAHUA_HOST"], d["DAHUA_PORT"], d["DAHUA_USER"], d["DAHUA_PASSWORD"]) == \
        ("10.0.0.9", "8081", "admin", "p")
    assert "CAMERA_HOST" not in d

    i = ingest.child_env(cameras.Camera(id="I1", name="I1", host="10.0.0.1", port=80,
                                        type="iflow", user="u", password="p"), base={})
    assert (i["CAMERA_HOST"], i["CAMERA_USER"]) == ("10.0.0.1", "u")
    assert "DAHUA_HOST" not in i


def test_run_camera_picks_listener_by_type(monkeypatch):
    """run_camera должен звать listen именно того listener'а, который соответствует типу."""
    called = {}

    class FakeListener:
        def __init__(self, tag):
            self.tag = tag

        def listen(self, on_event):
            called[self.tag] = True

    monkeypatch.setattr(dahua_listener, "listen", FakeListener("dahua").listen, raising=False)
    monkeypatch.setattr(ingest, "open_db", lambda *a, **k: None)

    cam = cameras.Camera(id="D1", name="D1", host="10.0.0.9", port=8081,
                         type="dahua", user="admin", password="p")
    monkeypatch.setenv("DAHUA_OUT_DIR", "/tmp/dahua-test-out")
    ingest.run_camera(cam)
    assert called.get("dahua") is True


# ---------- приём событий ----------
def test_dahua_event_becomes_db_row():
    """Событие dahua_listener -> строка таблицы events (тот же путь, что у iFlow)."""
    ev = {"plate": "А123ВС77", "original_plate": None,
          "event_time": "2026-04-09 14:21:04", "received_at": "2026-04-09 14:21:05",
          "confidence": None, "direction": None, "stamp": None}
    row = ingest.event_to_row(ev, "D1")
    assert row["plate"] == "A123BC77"      # кириллица -> латиница
    assert row["camera_id"] == "D1"
    assert row["event_time"] == "2026-04-09 14:21:04"
    assert row["photo"] is None and row["confidence"] is None


def test_dahua_listener_calls_on_event(tmp_path, monkeypatch):
    """Разбор строки потока: номер достаётся и уходит в колбэк."""
    monkeypatch.setattr(dahua_listener, "OUT_DIR", str(tmp_path))
    got = []
    text = json.dumps({
        "Object": {"ObjectID": 1, "ObjectType": "Plate", "Text": "9P08278"},
        "TrafficCar": {"PlateNumber": "9P08278"},
        "UTC": 1775733664, "UTCMS": 232,
    })
    counters = {"bytes": 0, "events": 0, "plates": 0}
    dahua_listener._handle_json(text, {"code": "TrafficJunction", "action": "Pulse", "index": 0},
                                str(tmp_path / "raw.log"), counters,
                                on_event=lambda e: got.append(e))
    assert counters == {"bytes": 0, "events": 1, "plates": 1}
    assert len(got) == 1 and got[0]["plate"] == "9P08278"
    assert got[0]["event_time"] and got[0]["code"] == "TrafficJunction"


def test_dahua_listener_multiline_json(tmp_path, monkeypatch):
    """Камера отдаёт JSON многострочным — сборка по глубине скобок должна его склеить."""
    monkeypatch.setattr(dahua_listener, "OUT_DIR", str(tmp_path))
    stream = ("--myboundary\nContent-Type: text/plain\n\n"
              "Code=TrafficJunction;action=Pulse;index=0;data={\n"
              '   "Object": {"ObjectID": 1, "ObjectType": "Plate", "Text": "A777АА77"},\n'
              '   "TrafficCar": {"PlateNumber": "A777АА77"},\n'
              '   "UTC": 1775733664,\n'
              '   "UTCMS": 0\n}\n\n')
    lines = [ln.encode() + b"\n" for ln in stream.split("\n") if ln != ""]
    collected, brace, buf, meta = [], 0, [], None
    for raw in lines:
        line = raw.decode().rstrip("\r\n")
        if buf:
            buf.append(line)
            brace += dahua_listener._brace_delta(line)
            if brace <= 0:
                collected.append("\n".join(buf))
                buf, brace = [], 0
            continue
        m = dahua_listener.CODE_RE.match(line)
        if m:
            meta = {"code": m.group("code")}
            buf, brace = [m.group("data")], dahua_listener._brace_delta(m.group("data"))
    assert len(collected) == 1
    obj = json.loads(collected[0])
    assert dahua_listener._extract_plate(obj) == ("A777АА77", "Object.Text")