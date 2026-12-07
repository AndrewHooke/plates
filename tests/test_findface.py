import ast
import json
import os
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ingest  # noqa: E402
from app import findface  # noqa: E402
from app.cameras import Camera  # noqa: E402

SAMPLE = Path(__file__).parent / "fixtures" / "ffmulti_sample.json"


def sample():
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def test_fixture_matches_root_sample():
    root = Path(__file__).parent.parent / "ffmulti.json"
    if root.exists():  # корневой файл — python-repr
        assert ast.literal_eval(root.read_text(encoding="utf-8")) == sample()


def ffcam(**kw):
    d = dict(id="FF-1", name="КПП 2", type="findface", host="192.168.66.104", ff_camera_id=140)
    d.update(kw)
    return Camera(**d)


def test_parse_sample():
    ev = sample()[0]
    row = findface.parse_webhook_event(ev, [ffcam()])
    assert row["plate"] == "C157OX43" and row["raw_plate"] == "C157OX43"
    assert row["camera_id"] == "FF-1"
    assert row["confidence"] == pytest.approx(0.9979, abs=1e-4)
    assert row["event_time"] == "2026-12-07 13:42:52"  # московское время без пересчёта зоны
    assert row["_photo_url"].endswith(".jpg")


def test_cyrillic_plate_normalized():
    ev = sample()[0]
    ev["features"]["license_plate_number"]["name"] = "С157ОХ43"  # кириллица
    row = findface.parse_webhook_event(ev, [ffcam()])
    assert row["plate"] == "C157OX43" and row["raw_plate"] == "С157ОХ43"


@pytest.mark.parametrize("cams", [
    [],
    [ffcam(host="10.0.0.1")],
    [ffcam(ff_camera_id=141)],
    [ffcam(enabled=False)],
    [ffcam(type="iflow")],
])
def test_foreign_or_disabled_camera_ignored(cams):
    assert findface.parse_webhook_event(sample()[0], cams) is None


@pytest.mark.parametrize("name", ["", "  ", None, "unknown"])
def test_empty_plate_ignored(name):
    ev = sample()[0]
    ev["features"]["license_plate_number"]["name"] = name
    assert findface.parse_webhook_event(ev, [ffcam()]) is None
    del ev["features"]["license_plate_number"]
    assert findface.parse_webhook_event(ev, [ffcam()]) is None


def test_parse_screenshot():
    assert findface.parse_screenshot("http://192.168.66.104/cameras/140/screenshot/") == ("192.168.66.104", 140)
    assert findface.parse_screenshot("http://h/other") is None
    assert findface.parse_screenshot(None) is None


class PhotoServer:
    """Локальный сервер, отдающий «фото» и считающий обращения."""

    def __init__(self):
        outer = self
        self.hits = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "6")
                self.end_headers()
                self.wfile.write(b"JPEG!!")

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def photo_srv():
    s = PhotoServer()
    yield s
    s.close()


def event_for(cam_host, photo_url):
    ev = sample()[0]
    ev["camera"]["screenshot"] = f"http://{cam_host}/cameras/140/screenshot/"
    ev["fullframe"] = photo_url
    return ev


def test_store_dedup_and_photo_download(tmp_path, photo_srv):
    url = f"http://127.0.0.1:{photo_srv.port}/p.jpg"
    cam = ffcam(host="127.0.0.1")
    conn = ingest.open_db(f"sqlite:///{tmp_path}/r.db")
    row = findface.parse_webhook_event(event_for("127.0.0.1", url), [cam])
    eid = findface.store_event(conn, row, str(tmp_path / "ph"))
    assert eid
    name = conn.execute("SELECT photo FROM events").fetchone()[0]
    assert name == f"ff_{row['_ff_id']}.jpg"
    assert (tmp_path / "ph" / name).read_bytes() == b"JPEG!!"
    row2 = findface.parse_webhook_event(event_for("127.0.0.1", url), [cam])  # повторная доставка
    assert findface.store_event(conn, row2, str(tmp_path / "ph")) is None
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    assert len(photo_srv.hits) == 1  # дубль фото не качал


def test_download_failure_falls_back_to_url(tmp_path):
    cam = ffcam(host="127.0.0.1")
    conn = ingest.open_db(f"sqlite:///{tmp_path}/r.db")
    url = "http://127.0.0.1:1/p.jpg"  # порт закрыт
    row = findface.parse_webhook_event(event_for("127.0.0.1", url), [cam])
    findface.store_event(conn, row, str(tmp_path / "ph"))
    assert conn.execute("SELECT photo FROM events").fetchone()[0] == url


def test_ssrf_foreign_host_not_downloaded(tmp_path, photo_srv):
    cam = ffcam(host="192.168.66.104")
    conn = ingest.open_db(f"sqlite:///{tmp_path}/r.db")
    row = findface.parse_webhook_event(event_for("192.168.66.104", f"http://127.0.0.1:{photo_srv.port}/p.jpg"), [cam])
    findface.store_event(conn, row, str(tmp_path / "ph"))
    assert photo_srv.hits == []
    assert conn.execute("SELECT photo FROM events").fetchone()[0] is None
    assert findface.download_photo("file:///etc/passwd", "", str(tmp_path), "x.jpg") is None


def post(port, data, path="/any/path"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_http_webhook_end_to_end(tmp_path, photo_srv):
    cam = ffcam(host="127.0.0.1")
    db = f"sqlite:///{tmp_path}/r.db"
    srv = findface.make_server(0, get_cams=lambda: [cam], db_url=db, photo_dir=str(tmp_path / "ph"),
                               host="127.0.0.1")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        good = event_for("127.0.0.1", f"http://127.0.0.1:{photo_srv.port}/p.jpg")
        foreign = event_for("10.9.9.9", "")
        assert post(port, json.dumps([good, foreign]).encode()) == 200
        assert post(port, json.dumps(good).encode()) == 200  # одиночный dict, дубль
        assert post(port, b"{not json") == 400
        conn = ingest.open_db(db)
        rows = conn.execute("SELECT plate, camera_id, event_time, photo FROM events").fetchall()
        assert len(rows) == 1
        assert rows[0][:3] == ("C157OX43", "FF-1", "2026-12-07 13:42:52")
        assert rows[0][3].startswith("ff_") and (tmp_path / "ph" / rows[0][3]).exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_port_busy_does_not_raise(capsys):
    srv = findface.make_server(0, get_cams=lambda: [], host="127.0.0.1")
    try:
        assert findface.start_webhook(srv.server_address[1], get_cams=lambda: [], host="127.0.0.1") is None
        assert "порт" in capsys.readouterr().out
    finally:
        srv.server_close()
