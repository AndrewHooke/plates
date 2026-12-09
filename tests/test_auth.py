import json

import pytest
from fastapi.testclient import TestClient

from app import cameras, local

IFLOW = {"name": "Въезд-1", "type": "iflow", "host": "10.1.1.1", "port": 8080, "user": "u", "password": "pw-secret"}
FF = {"name": "FF-1", "type": "findface", "host": "10.2.2.2", "ff_camera_id": 7}


def test_state_and_setup_once(anon_client):
    c = anon_client
    assert c.get("/api/auth/state").json() == {"setup_required": True, "user": None}
    assert c.post("/api/auth/setup", json={"username": "ab", "password": "secret1"}).status_code == 422
    assert c.post("/api/auth/setup", json={"username": "admin", "password": "123"}).status_code == 422
    r = c.post("/api/auth/setup", json={"username": "admin", "password": "secret1"})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    assert "sv_session" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
    st = c.get("/api/auth/state").json()
    assert st["setup_required"] is False and st["user"]["username"] == "admin"
    assert c.post("/api/auth/setup", json={"username": "other", "password": "secret1"}).status_code == 409


def test_login_logout(client):
    client.post("/api/auth/logout")
    assert client.get("/api/auth/state").json()["user"] is None
    r = client.post("/api/auth/login", json={"username": "ADMIN", "password": "secret1"})  # логин без регистра
    assert r.status_code == 200 and r.json()["username"] == "admin"
    assert client.get("/api/cameras").status_code == 200
    client.post("/api/auth/logout")
    assert client.get("/api/cameras").status_code == 401


def test_bad_login_same_message_and_rate_limit(client):
    client.post("/api/auth/logout")
    a = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    b = client.post("/api/auth/login", json={"username": "nobody", "password": "wrong"})
    assert a.status_code == b.status_code == 401
    assert a.json() == b.json() == {"detail": "Неверный логин или пароль"}
    for _ in range(9):
        client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert client.post("/api/auth/login", json={"username": "admin", "password": "secret1"}).status_code == 429


def test_password_stored_hashed(client):
    with local.conn() as c:
        h = c.execute("SELECT password_hash FROM users").fetchone()[0]
        t = c.execute("SELECT token_hash FROM auth_sessions").fetchone()[0]
    assert h.startswith("pbkdf2_sha256$") and "secret1" not in h
    assert t != client.cookies.get("sv_session") and len(t) == 64


@pytest.mark.parametrize("method,url", [
    ("get", "/api/config"), ("get", "/api/cameras"), ("get", "/api/watch/cameras"),
    ("get", "/api/watch/A1/list"), ("get", "/api/photo/1"), ("get", "/api/photo/1/image"),
    ("get", "/api/blacklist"), ("get", "/api/events"), ("post", "/api/check"),
    ("get", "/api/admin/cameras"), ("get", "/api/admin/users"),
])
def test_requires_login(anon_client, method, url):
    r = getattr(anon_client, method)(url)
    assert r.status_code == 401 and r.json() == {"detail": "Требуется вход"}


def test_public_endpoints(anon_client):
    assert anon_client.get("/api/health").status_code == 200
    assert anon_client.get("/api/auth/state").status_code == 200


def test_user_forbidden_on_admin_but_has_rest(user_client, rec):
    for m, u in [("get", "/api/admin/cameras"), ("post", "/api/admin/cameras"),
                 ("get", "/api/admin/users"), ("delete", "/api/admin/users/1"),
                 ("put", "/api/admin/cameras/A1")]:
        r = getattr(user_client, m)(u)
        assert r.status_code == 403 and r.json() == {"detail": "Только для администратора"}, (m, u)
    assert user_client.get("/api/auth/state").json()["user"]["role"] == "user"
    assert user_client.get("/api/cameras").status_code == 200
    assert user_client.get("/api/watch/cameras").status_code == 200
    assert user_client.post("/api/session", json={"cameras_a": ["A1"], "cameras_b": ["B1"],
                                                  "lookback_minutes": 5}).status_code == 200
    assert user_client.post("/api/check", json={"plate": "A123BC197"}).status_code == 200


# ---------- пользователи ----------
def test_users_crud_and_guards(client, user_client):
    users = client.get("/api/admin/users").json()
    assert [u["username"] for u in users] == ["admin", "ivan"]
    assert all(set(u) == {"id", "username", "role", "email", "created_at"} for u in users)
    admin_id, ivan_id = users[0]["id"], users[1]["id"]
    assert client.delete(f"/api/admin/users/{admin_id}").status_code == 409  # себя
    assert client.put(f"/api/admin/users/{admin_id}", json={"role": "user"}).status_code == 409  # последний админ
    assert client.post("/api/admin/users", json={"username": "IVAN", "password": "abcdef"}).status_code == 409
    assert client.post("/api/admin/users", json={"username": "x", "password": "abcdef"}).status_code == 422
    # смена пароля сбрасывает сессии пользователя
    assert user_client.get("/api/cameras").status_code == 200
    assert client.put(f"/api/admin/users/{ivan_id}", json={"password": "new-pass1"}).status_code == 200
    assert user_client.get("/api/cameras").status_code == 401
    assert user_client.post("/api/auth/login", json={"username": "ivan", "password": "new-pass1"}).status_code == 200
    # второй админ: теперь первого можно понизить, но не последнего
    assert client.put(f"/api/admin/users/{ivan_id}", json={"role": "admin"}).json()["role"] == "admin"
    assert client.put(f"/api/admin/users/{admin_id}", json={"role": "user"}).status_code == 200
    assert client.get("/api/admin/users").status_code == 403  # сам понизил себя
    assert user_client.delete(f"/api/admin/users/{admin_id}").status_code == 200
    assert user_client.delete(f"/api/admin/users/{ivan_id}").status_code == 409  # себя
    assert client.get("/api/cameras").status_code == 401  # сессия удалённого сброшена


def test_bootstrap_admin_from_env(rec, monkeypatch):
    monkeypatch.setenv("ADMIN_USER", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "boss-pass")
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/api/auth/state").json()["setup_required"] is False
        assert c.post("/api/auth/login", json={"username": "boss", "password": "boss-pass"}).json()["role"] == "admin"


# ---------- камеры ----------
def test_cameras_admin_crud(client):
    assert [c["id"] for c in client.get("/api/admin/cameras").json()] == ["A1", "A2", "B1", "B2"]  # сидирование
    r = client.post("/api/admin/cameras", json=IFLOW)
    assert r.status_code == 200
    cam = r.json()
    assert cam == {"id": "Въезд-1", "name": "Въезд-1", "type": "iflow", "host": "10.1.1.1", "port": 8080,
                   "user": "u", "has_password": True, "ff_camera_id": None, "enabled": True}
    assert "pw-secret" not in json.dumps(client.get("/api/admin/cameras").json())
    assert "Въезд-1" in cameras.configured_ids()  # кэш обновлён
    # правка: пустой пароль = оставить; имя меняется, id нет
    r = client.put("/api/admin/cameras/Въезд-1", json={"name": "Новое имя", "host": "10.1.1.9",
                                                       "password": "", "enabled": False})
    assert r.status_code == 200 and r.json()["id"] == "Въезд-1" and r.json()["name"] == "Новое имя"
    assert local.cameras_get("Въезд-1")["password"] == "pw-secret"
    assert [c.enabled for c in cameras.configured() if c.id == "Въезд-1"] == [False]
    client.put("/api/admin/cameras/Въезд-1", json={"password": "other"})
    assert local.cameras_get("Въезд-1")["password"] == "other"
    assert client.put("/api/admin/cameras/Въезд-1", json={"type": "findface"}).status_code == 422
    assert client.put("/api/admin/cameras/NOPE", json={}).status_code == 404
    assert client.delete("/api/admin/cameras/Въезд-1").json() == {"deleted": True}
    assert client.delete("/api/admin/cameras/Въезд-1").status_code == 404
    assert "Въезд-1" not in cameras.configured_ids()


def test_camera_validation_and_duplicates(client):
    bad = [
        {k: v for k, v in IFLOW.items() if k != "type"},          # type обязателен
        {**IFLOW, "type": "other"},
        {**IFLOW, "host": ""}, {**IFLOW, "port": 0}, {**IFLOW, "port": 70000},
        {k: v for k, v in IFLOW.items() if k != "password"},       # пароль при создании
        {**IFLOW, "name": " "},
        {**FF, "ff_camera_id": 0}, {**FF, "ff_camera_id": None}, {**FF, "host": ""},
    ]
    for b in bad:
        assert client.post("/api/admin/cameras", json=b).status_code == 422, b
    assert client.post("/api/admin/cameras", json=FF).status_code == 200
    assert client.post("/api/admin/cameras", json={**FF, "name": "FF-2", "ff_camera_id": 8}).json()["has_password"] is False
    assert client.post("/api/admin/cameras", json=FF).status_code == 409                       # то же имя
    assert client.post("/api/admin/cameras", json={**FF, "name": "FF-3"}).status_code == 409   # та же пара
    assert client.post("/api/admin/cameras", json={**IFLOW, "name": "A1"}).status_code == 409  # имя = id сидированной
    assert client.put("/api/admin/cameras/FF-2", json={"ff_camera_id": 7}).status_code == 409
    assert client.put("/api/admin/cameras/FF-2", json={"name": "FF-1"}).status_code == 409
    cams = {c["id"]: c for c in client.get("/api/cameras?days=5").json()}
    assert cams["FF-1"]["type"] == "findface" and cams["A1"]["type"] == "iflow"


def test_seed_once_from_file(client, tmp_path):
    ids = client.get("/api/admin/cameras").json()
    assert len(ids) == 4 and local.meta_get("cameras_seeded") == "1"
    client.delete("/api/admin/cameras/A1")
    # файл по-прежнему на месте, но повторно не импортируется
    assert [c.id for c in cameras.reload()] == ["A2", "B1", "B2"]


def test_load_cameras_file_types(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"cameras": [{"id": "F", "host": "h", "type": "findface", "ff_camera_id": 3},
                                         {"id": "I", "host": "h2"}]}))
    f, i = cameras.load_cameras(p)
    assert (f.type, f.ff_camera_id, i.type, i.ff_camera_id) == ("findface", 3, "iflow", None)
    p.write_text(json.dumps({"cameras": [{"id": "F", "host": "h", "type": "findface"}]}))
    with pytest.raises(cameras.CameraConfigError, match="ff_camera_id"):
        cameras.load_cameras(p)


def test_deleted_camera_becomes_archived(client, rec):
    rec.add("A111AA77", "A1")
    w = client.get("/api/watch/cameras").json()
    assert "A1" in [c["id"] for c in w["active"]] and w["active"][0]["type"] == "iflow"
    client.delete("/api/admin/cameras/A1")
    w = client.get("/api/watch/cameras").json()
    assert "A1" not in [c["id"] for c in w["active"]]
    assert [c["id"] for c in w["archived"]] == ["A1"] and w["archived"][0]["events_count"] == 1
    assert client.get("/api/watch/A1/list").status_code == 200  # архивная камера доступна
