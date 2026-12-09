"""Профиль пользователя: GET/PUT /api/me, подписки на уведомления, проверка почты, email в админке."""
import pytest


@pytest.fixture(autouse=True)
def _no_smtp(monkeypatch):
    """Тесты не должны запускать фоновую рассылку и ходить в сеть."""
    for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"):
        monkeypatch.delenv(key, raising=False)


def test_me_profile_defaults(client):
    d = client.get("/api/me").json()
    assert d["username"] == "admin" and d["role"] == "admin"
    assert d["email"] is None
    assert d["smtp_configured"] is False
    assert d["notifications"] == {"monitor": False, "watch": {}}


def test_me_requires_login(anon_client):
    assert anon_client.get("/api/me").status_code == 401
    assert anon_client.put("/api/me", json={"email": "a@b.ru"}).status_code == 401
    assert anon_client.post("/api/me/test-email").status_code == 401


def test_me_email_set_validate_clear(client):
    assert client.put("/api/me", json={"email": "не почта"}).status_code == 422
    assert client.put("/api/me", json={"email": "ivan@example.com"}).json()["email"] == "ivan@example.com"
    assert client.get("/api/me").json()["email"] == "ivan@example.com"
    assert client.put("/api/me", json={"email": ""}).json()["email"] is None
    assert client.get("/api/me").json()["email"] is None


def test_me_notifications_validation_and_save(client, rec):
    r = client.put("/api/me/notifications", json={
        "monitor": True,
        "watch": [{"camera_id": "B1", "in_list": True, "out_list": False},
                  {"camera_id": "A1", "in_list": False, "out_list": True},
                  {"camera_id": "A2", "in_list": False, "out_list": False}]})
    assert r.status_code == 200
    assert r.json() == {"monitor": True,
                        "watch": {"B1": {"in_list": True, "out_list": False},
                                  "A1": {"in_list": False, "out_list": True}}}
    assert client.get("/api/me").json()["notifications"] == r.json()
    # архивная камера (есть события, нет в настройке) допустима
    rec.add("A111AA77", "OLD")
    r = client.put("/api/me/notifications", json={"monitor": False,
                                                  "watch": [{"camera_id": "OLD", "out_list": True}]})
    assert r.status_code == 200 and "OLD" in r.json()["watch"]
    # неизвестная камера
    r = client.put("/api/me/notifications", json={"monitor": False,
                                                  "watch": [{"camera_id": "NOPE", "in_list": True}]})
    assert r.status_code == 422 and r.json()["detail"] == "Неизвестная камера: NOPE"
    # сохранённое не изменилось
    assert client.get("/api/me").json()["notifications"]["monitor"] is False


def test_me_notifications_reset(client):
    client.put("/api/me/notifications", json={"monitor": True, "watch": [{"camera_id": "B1", "in_list": True}]})
    assert client.put("/api/me/notifications", json={"monitor": False, "watch": []}).json() == \
        {"monitor": False, "watch": {}}
    assert client.get("/api/me").json()["notifications"] == {"monitor": False, "watch": {}}


def test_test_email_requires_email_and_smtp(client, monkeypatch):
    assert client.post("/api/me/test-email").status_code == 422
    client.put("/api/me", json={"email": "ivan@example.com"})
    r = client.post("/api/me/test-email")
    assert r.status_code == 409 and r.json()["detail"] == "Отправка почты не настроена администратором"


def test_test_email_reports_smtp_error(client, monkeypatch):
    client.put("/api/me", json={"email": "ivan@example.com"})
    monkeypatch.setenv("SMTP_HOST", "mail.invalid")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.setenv("SMTP_TIMEOUT", "2")

    def boom(*a, **kw):
        from app import notify
        raise notify.NotifyError("Не удалось отправить письмо")

    monkeypatch.setattr("smtplib.SMTP", boom)
    r = client.post("/api/me/test-email")
    assert r.status_code == 502 and r.json()["detail"] == "Не удалось отправить письмо"


def test_test_email_sends_through_smtp(client, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent.append(("connect", host, port))

        def starttls(self):
            sent.append(("starttls",))

        def login(self, user, password):
            sent.append(("login", user))

        def send_message(self, msg):
            sent.append(("send", msg["To"], msg["Subject"]))

        def quit(self):
            pass

    monkeypatch.setenv("SMTP_HOST", "mail.local")
    monkeypatch.setenv("SMTP_SECURITY", "none")
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    client.put("/api/me", json={"email": "ivan@example.com"})
    assert client.post("/api/me/test-email").json() == {"sent": True}
    assert ("send", "ivan@example.com", "Светофор: проверка почты") in sent


def test_admin_users_email(client):
    r = client.post("/api/admin/users", json={"username": "ivan", "password": "ivan-pass",
                                              "email": "ivan@example.com"})
    assert r.status_code == 200 and r.json()["email"] == "ivan@example.com"
    users = {u["username"]: u for u in client.get("/api/admin/users").json()}
    assert users["ivan"]["email"] == "ivan@example.com" and users["admin"]["email"] is None
    uid = users["ivan"]["id"]
    # отсутствие поля email не меняет почту, пустая строка — очищает
    assert client.put(f"/api/admin/users/{uid}", json={"role": "user"}).json()["email"] == "ivan@example.com"
    assert client.put(f"/api/admin/users/{uid}", json={"email": ""}).json()["email"] is None
    assert client.post("/api/admin/users", json={"username": "petr", "password": "petr-pass",
                                                 "email": "плохая почта"}).status_code == 422


def test_config_reports_smtp(client, monkeypatch):
    cfg = client.get("/api/config").json()
    assert cfg["smtp_configured"] is False and cfg["notify_poll_seconds"] == 10
    monkeypatch.setenv("SMTP_HOST", "mail.local")
    monkeypatch.setenv("NOTIFY_POLL_SECONDS", "5")
    cfg = client.get("/api/config").json()
    assert cfg["smtp_configured"] is True and cfg["notify_poll_seconds"] == 5