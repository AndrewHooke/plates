import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ingest  # noqa: E402


def test_normalize():
    assert ingest.normalize_plate(" a 123-bc 197 ") == "А123ВС197"
    assert ingest.normalize_plate(None) == ""
    assert ingest.normalize_plate("А12_ВС197") == "А12_ВС197"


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
    assert row["plate"] == "А123ВС197" and row["raw_plate"] == "a123bc197"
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


def test_camera_id(monkeypatch):
    monkeypatch.delenv("CAMERA_ID", raising=False)
    assert ingest.default_camera_id("192.168.1.37") == "CAM-37"
    monkeypatch.setenv("CAMERA_ID", "CAM-9")
    assert ingest.default_camera_id("1.2.3.4") == "CAM-9"


def test_db_and_demo(tmp_path):
    url = f"sqlite:///{tmp_path}/r.db"
    conn = ingest.open_db(url)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    idx = {r[1] for r in conn.execute("PRAGMA index_list(events)")}
    assert {"ix_events_time", "ix_events_cam_time"} <= idx
    gen = ingest.DemoGenerator(seed=1)
    ingest.seed_history(conn, gen, days=6, count=200)
    rows = conn.execute("SELECT plate, confidence, camera_id FROM events").fetchall()
    assert len(rows) == 200
    assert any("_" in p or "?" in p for p, _, _ in rows)
    assert all(c in ingest.DEMO_CAMERAS for _, _, c in rows)
    ingest.insert_row(conn, ingest.event_to_row({"plate": "A1", "stamp": "s"}, "X"))
