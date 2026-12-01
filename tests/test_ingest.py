import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ingest  # noqa: E402
from app.cameras import Camera  # noqa: E402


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


def test_supervise_restarts_and_stops(capsys):
    cams = [Camera(id="C1", name="C1", host="h1", password="topsecret"), Camera(id="C2", name="C2", host="h2")]
    spawned = []

    def spawn(cam):
        p = FakeProc(code=1 if (cam.id == "C1" and len(spawned) < 2) else None)  # первый C1 сразу падает
        spawned.append((cam.id, p))
        return p

    class Stop:
        n = 0

        def is_set(self):
            return self.n > 3

    stop = Stop()

    def sleep(_):
        stop.n += 1

    ingest.supervise(cams, restart_delay=0, spawn=spawn, sleep=sleep, stop=stop)
    ids = [i for i, _ in spawned]
    assert ids.count("C1") == 2 and ids.count("C2") == 1  # C1 перезапущен
    assert all(p.terminated or p.code is not None for _, p in spawned)
    assert "topsecret" not in capsys.readouterr().out


def test_main_errors(tmp_path, monkeypatch):
    f = tmp_path / "c.json"
    monkeypatch.setenv("CAMERAS_FILE", str(f))
    with pytest.raises(SystemExit, match="нет камер"):  # файла нет
        ingest.main([])
    f.write_text('{"cameras":[{"id":"A","host":"h"}]}')
    with pytest.raises(SystemExit, match="не найдена"):
        ingest.main(["--camera", "ZZ"])
    f.write_text('{"cameras":[{"id":"A"}]}')
    with pytest.raises(SystemExit, match="ошибка конфигурации"):
        ingest.main([])
