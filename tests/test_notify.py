"""Уведомления на почту: миграция, watermark, выбор получателей, тексты писем, лимит частоты."""
import sqlite3
from email.utils import parsedate_to_datetime

import pytest

from app import auth, db, local, notify


class FakeSender:
    """Отправитель-заглушка: собирает submit() и ничего не шлёт (сети в тестах нет)."""

    def __init__(self):
        self.items = []

    def submit(self, to, subject, text, html=None, photo=None):
        self.items.append({"to": to, "subject": subject, "text": text, "html": html, "photo": photo})

    def stop(self, timeout=5.0):
        pass


def setup_user(username, email, prefs=None):
    u = local.users_create(username, auth.hash_password("secret1"), "user", email=email)
    if prefs:
        local.notify_prefs_set(u["id"], prefs.get("monitor", False), prefs.get("watch", {}))
    return u


def start_session(client, a=("A1", "A2"), b=("B1",)):
    """Сессия + журнал ролей «с начала времён» (события теста добавляются задним числом)."""
    r = client.post("/api/session", json={"cameras_a": list(a), "cameras_b": list(b), "lookback_minutes": 60})
    assert r.status_code == 200, r.text
    with local.conn() as c:
        c.execute("UPDATE role_log SET since='2000-01-01 00:00:00'")
    return r.json()


def with_smtp(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "mail.invalid")
    monkeypatch.delenv("SMTP_SECURITY", raising=False)


def poll(monkeypatch, sender=None):
    """Тик рассылки при включённом SMTP (реальная отправка не выполняется — sender фейковый)."""
    with_smtp(monkeypatch)
    sender = sender or FakeSender()
    notify.reset_rate_limiter()
    notify.poll_once(sender)
    return sender


def test_migration_adds_email_column(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE "
              "COLLATE NOCASE, password_hash TEXT NOT NULL, role TEXT NOT NULL, created_at TEXT NOT NULL)")
    c.execute("INSERT INTO users(username,password_hash,role,created_at) "
              "VALUES ('old','h','user','2020-01-01 00:00:00')")
    c.commit()
    c.close()
    monkeypatch.setenv("LOCAL_DB_PATH", path)
    local._inited.discard(path)
    with local.conn() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(users)")]
    assert "email" in cols
    assert local.users_list()[0]["email"] is None


def test_first_poll_only_sets_watermark(rec, monkeypatch):
    setup_user("ivan", "ivan@example.com", {"monitor": True})
    rec.add("A123BC197", "A1", ago_min=5)
    rec.add("K999KK99", "B1", ago_min=1)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    sender = FakeSender()
    notify.poll_once(sender)  # SMTP не задан — только выставляем watermark
    assert sender.items == []
    assert local.meta_get("notify_last_id") == str(db.max_event_id())


def test_first_poll_with_smtp_only_sets_watermark(rec, monkeypatch):
    """Первый запуск при включённом SMTP: старое событие письма не порождает."""
    setup_user("ivan", "ivan@example.com", {"watch": {"A1": {"in_list": True, "out_list": True}}})
    rec.add("A111AA77", "A1", ago_min=5)
    with_smtp(monkeypatch)
    sender = FakeSender()
    notify.poll_once(sender)
    assert sender.items == []
    assert local.meta_get("notify_last_id") == str(db.max_event_id())
    # следующее событие уже обрабатывается
    rec.add("B222BB77", "A1", ago_min=0)
    assert [m["to"] for m in poll(monkeypatch).items] == ["ivan@example.com"]


def test_monitor_notification_and_priority(rec, client, monkeypatch):
    start_session(client)
    setup_user("ivan", "ivan@example.com", {"monitor": True})
    setup_user("olga", "olga@example.com")  # есть почта, но подписок нет
    rec.add("A123BC197", "A1", ago_min=10)  # в чёрном списке (камера А)
    notify.poll_once(FakeSender())  # watermark (SMTP ещё не задан)
    with_smtp(monkeypatch)
    rec.add("A123BC197", "B1", ago_min=1)  # камера Б: повод monitor
    sender = poll(monkeypatch)
    assert [m["to"] for m in sender.items] == ["ivan@example.com"]
    m = sender.items[0]
    assert m["subject"] == "Светофор: чёрный список — A123BC197"
    assert "чёрном списке" in m["text"] and "A123BC197" in m["text"] and "B1" in m["text"]
    assert m["html"] and "A123BC197" in m["html"]
    assert sender.items[0]["photo"] is None
    # событие обработано -> повторного письма нет
    assert poll(monkeypatch).items == []
    # номер не из чёрного списка — monitor не срабатывает
    rec.add("H000HH00", "B1", ago_min=0)
    assert poll(monkeypatch).items == []


def test_monitor_requires_b_interval_and_excluded(rec, client, monkeypatch):
    start_session(client)
    setup_user("ivan", "ivan@example.com", {"monitor": True})
    rec.add("A123BC197", "A1", ago_min=10)
    notify.poll_once(FakeSender())
    with_smtp(monkeypatch)
    rec.add("A123BC197", "A1", ago_min=0)  # камера А, а не Б -> monitor не срабатывает
    assert poll(monkeypatch).items == []
    # исключённый номер тоже не повод для письма
    client.post("/api/blacklist/exclude", json={"plate": "A123BC197"})
    rec.add("A123BC197", "B1", ago_min=0)
    assert poll(monkeypatch).items == []


def test_watch_in_and_out(rec, client, monkeypatch):
    setup_user("ivan", "ivan@example.com", {"watch": {"A1": {"in_list": True, "out_list": True}}})
    setup_user("olga", "olga@example.com")  # без подписок
    client.put("/api/watch/A1/list", json={"plates": ["A111AA77"]})
    rec.add("X000XX00", "A1", ago_min=5)  # опорное событие: ставим watermark
    notify.poll_once(FakeSender())
    with_smtp(monkeypatch)
    rec.add("A111AA77", "A1", ago_min=1)  # в списке -> watch_in
    rec.add("B222BB77", "A1", ago_min=1)  # не в списке -> watch_out
    rec.add("C333CC77", "A2", ago_min=1)  # подписки на A2 нет -> письма нет
    sender = poll(monkeypatch)
    by_plate = {p: [m for m in sender.items if p in m["subject"]]
                for p in ("A111AA77", "B222BB77", "C333CC77")}
    assert len(by_plate["A111AA77"]) == 1
    assert by_plate["A111AA77"][0]["subject"] == "Светофор: номер из списка — A111AA77 · Зона А"
    assert len(by_plate["B222BB77"]) == 1
    assert by_plate["B222BB77"][0]["subject"] == "Светофор: номера нет в списке — B222BB77 · Зона А"
    assert by_plate["C333CC77"] == []
    assert all(m["to"] == "ivan@example.com" for m in sender.items)
    assert "Время:" in sender.items[0]["text"]
    assert poll(monkeypatch).items == []  # повторный тик не дублирует


def test_watch_camera_subscription_scoped(rec, client, monkeypatch):
    """Подписка на in_list одной камеры не срабатывает на другой камере."""
    setup_user("ivan", "ivan@example.com", {"watch": {"A1": {"in_list": True}}})
    client.put("/api/watch/A1/list", json={"plates": ["A111AA77"]})
    rec.add("X000XX00", "A1", ago_min=5)
    notify.poll_once(FakeSender())
    with_smtp(monkeypatch)
    rec.add("A111AA77", "A2", ago_min=1)  # номер тот же, камера другая
    assert poll(monkeypatch).items == []


def test_monitor_priority_over_watch(rec, client, monkeypatch):
    start_session(client)
    local.notify_prefs_set(
        setup_user("ivan", "ivan@example.com")["id"], True, {"B1": {"in_list": True}})
    rec.add("A123BC197", "A1", ago_min=10)
    notify.poll_once(FakeSender())
    with_smtp(monkeypatch)
    client.put("/api/watch/B1/list", json={"plates": ["A123BC197"]})
    rec.add("A123BC197", "B1", ago_min=1)
    sender = poll(monkeypatch)
    assert len(sender.items) == 1 and "чёрный список" in sender.items[0]["subject"]


def test_rate_limit(rec, client, monkeypatch):
    setup_user("ivan", "ivan@example.com", {"watch": {"A1": {"in_list": True, "out_list": True}}})
    rec.add("X000XX00", "A1", ago_min=5)
    notify.poll_once(FakeSender())
    with_smtp(monkeypatch)
    monkeypatch.setenv("NOTIFY_MAX_PER_MINUTE", "2")
    for i in range(5):
        rec.add(f"A111AA7{i}", "A1", ago_min=1)
    assert len(poll(monkeypatch).items) == 2


def test_photo_attached_url_not_downloaded(rec, client, monkeypatch, tmp_path):
    setup_user("ivan", "ivan@example.com", {"watch": {"A1": {"in_list": True, "out_list": True}}})
    (tmp_path / "photos" / "p_0.jpg").write_bytes(b"\xff\xd8JPG")
    rec.add("X000XX00", "A1", ago_min=5)
    notify.poll_once(FakeSender())
    with_smtp(monkeypatch)
    rec.add("A111AA77", "A1", ago_min=1, pic="p_0.jpg")
    rec.add("A222AA77", "A1", ago_min=1, pic="http://cam/photo.jpg")
    attached = {m["subject"].split("— ")[-1].split(" · ")[0]: m["photo"] for m in poll(monkeypatch).items}
    assert attached["A111AA77"] == (b"\xff\xd8JPG", "image/jpeg")
    assert attached["A222AA77"] is None


def test_no_smtp_never_sends(rec, client, monkeypatch):
    setup_user("ivan", "ivan@example.com", {"watch": {"A1": {"in_list": True, "out_list": True}}})
    client.put("/api/watch/A1/list", json={"plates": ["A111AA77"]})
    monkeypatch.delenv("SMTP_HOST", raising=False)
    rec.add("A111AA77", "A1", ago_min=1)
    sender = FakeSender()
    notify.poll_once(sender)
    assert sender.items == []
    assert local.meta_get("notify_last_id") == str(db.max_event_id())


def test_build_message_fields(monkeypatch):
    monkeypatch.setenv("SMTP_FROM", "svetofor@example.local")
    m = notify.build_message("ivan@example.com", "Тема", "текст", "<p>html</p>", (b"img", "image/jpeg"))
    assert m["From"] == "svetofor@example.local" and m["To"] == "ivan@example.com"
    assert m["Subject"] == "Тема" and m["Auto-Submitted"] == "auto-generated"
    assert m["Message-ID"] and parsedate_to_datetime(m["Date"])
    assert [p["Content-ID"] for p in m.walk() if p["Content-ID"]] == ["<photo>"]
    big = (b"x" * (notify.MAX_PHOTO_BYTES + 1), "image/jpeg")
    assert not [p for p in notify.build_message("a@example.com", "s", "t", None, big).walk()
                if p["Content-ID"]]


def test_smtp_settings(monkeypatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    assert notify.smtp_settings() is None
    monkeypatch.setenv("SMTP_HOST", "mail.local")
    for key in ("SMTP_PORT", "SMTP_SECURITY", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"):
        monkeypatch.delenv(key, raising=False)
    s = notify.smtp_settings()
    assert (s["port"], s["security"], s["sender"], s["timeout"]) == (25, "none", "svetofor@localhost", 15.0)
    monkeypatch.setenv("SMTP_PORT", "465")
    assert notify.smtp_settings()["security"] == "ssl"
    monkeypatch.setenv("SMTP_PORT", "587")
    assert notify.smtp_settings()["security"] == "starttls"
    monkeypatch.setenv("SMTP_USER", "robot@local")
    assert notify.smtp_settings()["sender"] == "robot@local"


def test_validate_email():
    assert notify.validate_email("ivan@example.com") is None
    for bad in ["", "  ", "ivan", "ivan@", "@example.com", "ivan@example", "a b@example.com", None]:
        assert notify.validate_email(bad)
    assert notify.validate_email("x" * 250 + "@example.com")  # длиннее 254


def test_send_email_without_smtp_raises(monkeypatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    with pytest.raises(notify.NotifyError, match="не настроена"):
        notify.send_email("a@example.com", "s", "t")

def test_old_events_not_sent_after_gap(rec, client, monkeypatch):
    """Событие старше NOTIFY_CATCHUP_MINUTES не рассылается (нет потока старых писем после простоя)."""
    setup_user("ivan", "ivan@example.com", {"watch": {"A1": {"in_list": True, "out_list": True}}})
    client.put("/api/watch/A1/list", json={"plates": ["OLD00000"]})
    rec.add("X000XX00", "A1", ago_min=1)
    notify.poll_once(FakeSender())          # watermark
    with_smtp(monkeypatch)
    rec.add("OLD00000", "A1", ago_min=600)  # 10 часов назад
    assert poll(monkeypatch).items == []
    rec.add("A111AA77", "A1", ago_min=1)    # свежее событие — уже уходит
    items = poll(monkeypatch).items
    assert any("A111AA77" in m["subject"] for m in items)


def test_login_upgrades_to_starttls(monkeypatch):
    """Сервер не объявляет AUTH без TLS: приложение само повторяет вход через STARTTLS."""
    import smtplib

    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.esmtp_features = {"starttls": ""}   # сервер умеет STARTTLS
            self.tls = False

        def starttls(self, context=None):
            self.tls = True
            calls.append("starttls")

        def login(self, user, password):
            if not self.tls:                          # как у Exchange/Postfix: AUTH только в TLS
                raise smtplib.SMTPException("No suitable authentication method found.")
            calls.append("login")

        def send_message(self, msg):
            calls.append("send")

        def quit(self):
            pass

    monkeypatch.setenv("SMTP_HOST", "mail.local")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.delenv("SMTP_SECURITY", raising=False)
    monkeypatch.setenv("SMTP_USER", "robot")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    notify.send_email("ivan@example.com", "t", "t")
    assert calls == ["starttls", "login", "send"]


def test_login_error_mentions_auth_methods(monkeypatch):
    """Если TLS не помогает — в ошибке видно ответ сервера и подсказка, а не просто «SMTPException»."""
    import smtplib

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.esmtp_features = {}

        def login(self, user, password):
            raise smtplib.SMTPException("No suitable authentication method found.")

        def quit(self):
            pass

    monkeypatch.setenv("SMTP_HOST", "mail.local")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.setenv("SMTP_SECURITY", "none")
    monkeypatch.setenv("SMTP_USER", "robot")
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    with pytest.raises(notify.NotifyError) as ei:
        notify.send_email("ivan@example.com", "t", "t")
    msg = str(ei.value)
    assert "No suitable authentication method" in msg and "SMTP_SECURITY" in msg


def test_auth_without_tls_retried_with_starttls(monkeypatch):
    """Сервер не объявляет AUTH без шифрования: вход повторяется после STARTTLS (типично для Exchange)."""
    import smtplib

    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.esmtp_features = {"starttls": ""}   # STARTTLS умеет, AUTH — только внутри TLS
            self.tls = False

        def starttls(self, context=None):
            self.tls = True
            calls.append("starttls")

        def login(self, user, password):
            if not self.tls:
                raise smtplib.SMTPException("No suitable authentication method found.")
            calls.append("login")

        def send_message(self, msg):
            calls.append("send")

        def quit(self):
            pass

    monkeypatch.setenv("SMTP_HOST", "mail.local")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.delenv("SMTP_SECURITY", raising=False)
    monkeypatch.setenv("SMTP_USER", "robot")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    notify.send_email("ivan@example.com", "t", "t")
    assert calls == ["starttls", "login", "send"]


def test_login_error_explains_auth(monkeypatch):
    """Если TLS не помог, в тексте ошибки — ответ сервера и подсказка, а не просто «SMTPException»."""
    import smtplib

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.esmtp_features = {}

        def login(self, user, password):
            raise smtplib.SMTPException("No suitable authentication method found.")

        def quit(self):
            pass

    monkeypatch.setenv("SMTP_HOST", "mail.local")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.setenv("SMTP_SECURITY", "none")
    monkeypatch.setenv("SMTP_USER", "robot")
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    with pytest.raises(notify.NotifyError) as ei:
        notify.send_email("ivan@example.com", "t", "t")
    text = str(ei.value)
    assert "authentication method" in text and "SMTP_SECURITY" in text
