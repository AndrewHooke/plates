"""Архивные камеры: идентичность = (название, тип, host, ff_camera_id); удаление чистит сессию."""
from urllib.parse import quote

IF = {"name": "Въезд", "type": "iflow", "host": "10.1.1.1", "port": 80, "user": "u", "password": "pw"}
FF = {"name": "FF", "type": "findface", "host": "10.2.2.2", "ff_camera_id": 7}


def add(client, body):
    r = client.post("/api/admin/cameras", json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def arch(client):
    return {c["id"]: c for c in client.get("/api/watch/cameras").json()["archived"]}


def test_delete_cleans_session_and_hides_events(client, rec):
    cid = add(client, IF)
    rec.add("A111AA77", cid)
    rec.add("A111AA77", "B1")
    assert client.post("/api/session", json={"cameras_a": [cid], "cameras_b": ["B1"],
                                             "lookback_minutes": 60}).status_code == 200
    assert client.get("/api/events/history").status_code == 200
    assert client.get("/api/blacklist").json()[0]["camera_id"] == cid
    assert client.delete(f"/api/admin/cameras/{cid}").json() == {"deleted": True}
    s = client.get("/api/session/current").json()
    assert s["cameras_a"] == [] and s["cameras_b"] == ["B1"]
    assert client.get("/api/blacklist").json() == []
    assert all(e["camera_id"] != cid for e in client.get("/api/events/latest", params={"since": "2000-01-01T00:00:00"}).json())
    assert all(e["camera_id"] != cid for e in client.get("/api/events/history").json())
    assert client.get(f"/api/events?camera_id={cid}").json() == []
    a = arch(client)[cid]
    assert (a["type"], a["host"], a["ff_camera_id"], a["events_count"], a["name"]) == ("iflow", "10.1.1.1", None, 1, cid)
    assert a["deleted_at"] and "password" not in a
    assert client.get(f"/api/watch/{cid}/events").json()["items"]  # архивные события видны в «Списках камер»


def test_delete_last_camera_drops_session(client):
    cid = add(client, IF)
    client.post("/api/session", json={"cameras_a": [cid], "cameras_b": [], "lookback_minutes": 60})
    client.delete(f"/api/admin/cameras/{cid}")
    assert client.get("/api/session/current").status_code == 404


def test_same_camera_returns_from_archive(client, rec):
    cid = add(client, IF)
    rec.add("A111AA77", cid)
    client.put(f"/api/watch/{cid}/list", json={"plates": ["A111AA77"]})
    client.delete(f"/api/admin/cameras/{cid}")
    assert cid in arch(client)
    assert add(client, IF) == cid
    assert cid not in arch(client)
    act = {c["id"]: c for c in client.get("/api/watch/cameras").json()["active"]}
    assert act[cid]["events_count"] == 1 and act[cid]["list_count"] == 1
    assert (act[cid]["type"], act[cid]["host"], act[cid]["ff_camera_id"]) == ("iflow", "10.1.1.1", None)
    from app import local
    assert local.camera_history_list() == []


def test_same_name_other_host_is_new_camera(client, rec):
    cid = add(client, IF)
    rec.add("A111AA77", cid)
    client.delete(f"/api/admin/cameras/{cid}")
    new = add(client, {**IF, "host": "10.9.9.9"})
    assert new == "Въезд #2"
    a = arch(client)
    assert cid in a and a[cid]["host"] == "10.1.1.1" and a[cid]["events_count"] == 1
    assert client.get("/api/watch/" + quote(new, safe="") + "/list").json()["plates"] == []
    rec.add("A222AA77", new)
    act = {c["id"]: c for c in client.get("/api/watch/cameras").json()["active"]}
    assert act[new]["events_count"] == 1
    # старая (архивная) камера по-прежнему возвращается точным совпадением, новая удаляется -> #3
    client.delete("/api/admin/cameras/" + quote(new, safe=""))
    assert add(client, {**IF, "host": "10.8.8.8"}) == "Въезд #3"
    client.delete("/api/admin/cameras/" + quote("Въезд #3", safe=""))
    assert add(client, IF) == cid


def test_findface_other_ff_id_is_other_camera(client, rec):
    cid = add(client, FF)
    rec.add("A111AA77", cid)
    client.delete(f"/api/admin/cameras/{cid}")
    assert arch(client)[cid]["ff_camera_id"] == 7
    assert add(client, {**FF, "ff_camera_id": 8}) == "FF #2"
    assert cid in arch(client)
    client.delete("/api/admin/cameras/FF%20%232")  # имя активных уникально — освобождаем
    assert add(client, FF) == cid


def test_camera_without_snapshot_is_archived_and_conflicts(client, rec):
    rec.add("A111AA77", "OLD")  # удалена до появления снимков
    a = arch(client)["OLD"]
    assert (a["type"], a["host"], a["ff_camera_id"], a["deleted_at"], a["name"]) == (None, None, None, None, "OLD")
    assert add(client, {**IF, "name": "OLD"}) == "OLD #2"
    assert "OLD" in arch(client)
