import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ingest  # noqa: E402
from app.cameras import Camera, CameraConfigError  # noqa: E402


def test_normalize():
    assert ingest.normalize_plate(" a 123-bc 197 ") == "A123BC197"
    assert ingest.normalize_plate(None) == ""
    assert ingest.normalize_plate("A12_BC197") == "A12_BC197"


def test_time_naive():
    assert ingest.parse_event_time("2025-06-18T10:00:05") == "2025-06-18 10:00:05"


def test_time_tz_converted_to_local():
    got = ingest.parse_event_time("2025-06-18T10:00:05+03:00")
    exp = datetime(2025, 6, 18, 7, 0, 5, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    assert got == exp.strftime("%Y-%m-%d %H:%M:%S")
    got2 = ingest.parse_event_time("2025-06-18T07:00:05Z")
    assert got2 == got
    assert ingest.parse_event_time("2025-06-18T10:00:05.123+0300") == got


def test_time_fallback():
    r = datetime(2025, 1, 2, 3, 4, 5)
    assert ingest.parse_event_time("мусор", r) == "2025-01-02 03:04:05"
    assert ingest.parse_event_time(None, "2025-01-02T03:04:05") == "2025-01-02 03:04:05"


def test_confidence():
    assert ingest.parse_confidence("87") == 0.87
    assert ingest.parse_confidence("0.5") == 0.5
    assert ingest.parse_confidence(None) is None
    assert ingest.parse_confidence("x") is None


def test_event_to_row():
    ev = {"plate": "a123bc197", "event_time": "2025-06-18T10:00:05", "direction": "forward",
          "confidence": "91", "stamp": "20250618_100005_000001", "received_at": "2025-06-18T10:00:06"}
    row = ingest.event_to_row(ev, "CAM-1")
    assert row["plate"] == "A123BC197" and row["raw_plate"] == "a123bc197"
    assert row["photo"] == "20250618_100005_000001_0.jpg" and row["confidence"] == 0.91
    assert ingest.event_to_row({"plate": "unknown"}, "C") is None
    assert ingest.event_to_row({"plate": "  "}, "C") is None
    assert ingest.event_to_row({"plate": None}, "C") is None


def test_xml_via_listener(monkeypatch, tmp_path):
    monkeypatch.setenv("ANPR_SAVE_DIR", str(tmp_path))
    import anpr_listener
    xml = ("<EventNotificationAlert><dateTime>2025-06-18T10:00:05+03:00</dateTime><eventType>ANPR</eventType>"
           "<ANPR><licensePlate>K777KK77</licensePlate><confidenceLevel>64</confidenceLevel></ANPR>"
           "</EventNotificationAlert>")
    assert anpr_listener._tag(xml, "licensePlate") == "K777KK77"
    assert anpr_listener._tag(xml, "dateTime").startswith("2025")


def test_db_schema(tmp_path):
    url = f"sqlite:///{tmp_path}/r.db"
    conn = ingest.open_db(url)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    idx = {r[1] for r in conn.execute("PRAGMA index_list(events)")}
    assert {"ix_events_time", "ix_events_cam_time"} <= idx
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0  # пустая схема, без данных
    ingest.insert_row(conn, ingest.event_to_row({"plate": "A1", "stamp": "s"}, "X"))
    assert conn.execute("SELECT camera_id FROM events").fetchone()[0] == "X"


def test_no_demo_mode():
    assert not hasattr(ingest, "DemoGenerator") and not hasattr(ingest, "run_demo")
    with pytest.raises(SystemExit):
        ingest.main(["--demo"])


def test_child_env_does_not_leak_password_in_args():
    cam = Camera(id="C1", name="C1", host="10.0.0.5", port=8080, user="u", password="pw")
    env = ingest.child_env(cam, base={"X": "1"})
    assert env["CAMERA_HOST"] == "10.0.0.5:8080" and env["CAMERA_USER"] == "u"
    assert env["CAMERA_PASSWORD"] == "pw" and env["X"] == "1"
    assert Camera(id="C", name="C", host="h").address == "h"


class FakeProc:
    def __init__(self, code=None):
        self.code, self.terminated = code, False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated, self.code = True, 0

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        pass


def _cam(i, **kw):
    return Camera(id=i, name=i, host=kw.pop("host", "h" + i), **kw)


class _Stop:
    def __init__(self, n):
        self.n, self.k = n, 0

    def is_set(self):
        return self.k > self.n


def _run(get_cams, steps, spawn, on_step=None):
    stop = _Stop(steps)

    def sleep(_):
        stop.k += 1
        if on_step:
            on_step(stop.k)

    ingest.supervise(get_cams, restart_delay=0, spawn=spawn, sleep=sleep, stop=stop,
                     reconcile_interval=0, webhook=False)


def test_supervise_restarts_and_stops(capsys):
    cams = [_cam("C1", password="topsecret"), _cam("C2")]
    spawned = []

    def spawn(cam):
        p = FakeProc(code=1 if (cam.id == "C1" and len(spawned) < 2) else None)  # первый C1 сразу падает
        spawned.append((cam.id, p))
        return p

    _run(lambda: cams, 3, spawn)
    ids = [i for i, _ in spawned]
    assert ids.count("C1") == 2 and ids.count("C2") == 1  # C1 перезапущен
    assert all(p.terminated or p.code is not None for _, p in spawned)
    assert "topsecret" not in capsys.readouterr().out


def test_supervise_reconciles_camera_changes():
    state = {"cams": [_cam("C1"), _cam("C2")]}
    spawned = []

    def spawn(cam):
        p = FakeProc()
        spawned.append((cam, p))
        return p

    def on_step(k):
        if k == 1:  # C1 изменён, C2 выключен, добавлена C3 и камера findface (не для ingest)
            state["cams"] = [_cam("C1", password="new"), _cam("C2", enabled=False), _cam("C3"),
                             _cam("F1", type="findface", ff_camera_id=1)]

    _run(lambda: state["cams"], 3, spawn, on_step)
    ids = [c.id for c, _ in spawned]
    assert ids.count("C1") == 2 and ids.count("C2") == 1 and ids.count("C3") == 1 and "F1" not in ids
    by = {}
    for c, p in spawned:
        by.setdefault(c.id, []).append(p)
    assert by["C1"][0].terminated and by["C2"][0].terminated  # старые остановлены


def test_supervise_survives_no_cameras_and_config_errors():
    calls = []

    def get():
        calls.append(1)
        if len(calls) > 1:
            raise CameraConfigError("битый конфиг")
        return []

    _run(get, 3, lambda c: pytest.fail("spawn не ожидается"))
    assert len(calls) >= 2


def test_main_errors(monkeypatch):
    monkeypatch.setattr(ingest, "load_cameras", lambda: [_cam("A"), _cam("F", type="findface", ff_camera_id=1)])
    with pytest.raises(SystemExit, match="не найдена"):
        ingest.main(["--camera", "ZZ"])
    with pytest.raises(SystemExit, match="не найдена"):  # findface-камеру дочерний процесс не слушает
        ingest.main(["--camera", "F"])

    def bad():
        raise CameraConfigError("x")

    monkeypatch.setattr(ingest, "load_cameras", bad)
    with pytest.raises(SystemExit, match="ошибка конфигурации"):
        ingest.main(["--camera", "A"])
    called = []
    monkeypatch.setattr(ingest, "supervise", lambda *a, **k: called.append(1))
    ingest.main([])  # без камер супервизор не падает
    assert called
