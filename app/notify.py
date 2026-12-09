"""Уведомления на почту о событиях распознавания (только stdlib: smtplib/email/queue/threading).

Фоновый поток Notifier с заданным периодом читает из БД распознавания новые события (по возрастанию id),
находит получателей по подпискам (local.notify_targets) и передаёт письма в очередь Sender.
Логика одного тика — poll_once(sender): её можно вызывать в тестах с фейковым отправителем.

Водяной знак (local.meta_get("notify_last_id")) хранит id последнего обработанного события: при первом
запуске он выставляется на текущий максимум БЕЗ рассылки, поэтому старые события писем не порождают.
"""
from __future__ import annotations

import html as html_mod
import logging
import os
import queue
import re
import smtplib
import ssl
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from . import cameras as cameras_cfg
from . import db, local, photos, service
from .plates import normalize_plate

log = logging.getLogger("svetofor.notify")

WATERMARK_KEY = "notify_last_id"
MAX_EVENTS_PER_TICK = 200
MAX_PHOTO_BYTES = 8 * 1024 * 1024  # больше — не прикрепляем (письмо не должно «распухать»)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class NotifyError(Exception):
    """Ошибка отправки письма (понятный текст для оператора, без секретов)."""


# ---------- конфигурация (env читается при каждом вызове — удобно для тестов) ----------
def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def smtp_settings() -> dict | None:
    """Настройки SMTP из env или None, если рассылка выключена (SMTP_HOST не задан)."""
    host = _env("SMTP_HOST")
    if not host:
        return None
    try:
        port = int(_env("SMTP_PORT") or 25)
    except ValueError:
        port = 25
    security = _env("SMTP_SECURITY").lower()
    explicit = security in ("starttls", "ssl", "none")
    if not explicit:  # не задано — подбираем по порту (465 → ssl, 587 → starttls, иначе без шифрования)
        security = "ssl" if port == 465 else "starttls" if port == 587 else "none"
    user = _env("SMTP_USER")
    return {
        "host": host,
        "port": port,
        "security": security,
        "user": user,
        "password": os.environ.get("SMTP_PASSWORD") or "",
        "sender": _env("SMTP_FROM") or user or "svetofor@localhost",
        "timeout": float(_env_int("SMTP_TIMEOUT", 15)),
        "insecure": _env("SMTP_INSECURE").lower() in ("1", "true", "yes", "on"),
        "explicit_security": explicit,
    }


def poll_seconds() -> int:
    return max(1, _env_int("NOTIFY_POLL_SECONDS", 10))


def max_per_minute() -> int:
    return max(1, _env_int("NOTIFY_MAX_PER_MINUTE", 20))


def catchup_minutes() -> int:
    """Насколько назад письма ещё отправляются: событие старше — пропускается (без потока старых писем
    после включения SMTP, простоя приложения или долгого разбора очереди)."""
    return max(0, _env_int("NOTIFY_CATCHUP_MINUTES", 15))


def validate_email(s: str | None) -> str | None:
    """Простая проверка адреса: текст ошибки или None."""
    s = (s or "").strip()
    if not s:
        return "Укажите адрес почты"
    if len(s) > 254:
        return "Адрес почты слишком длинный (максимум 254 символа)"
    if not _EMAIL_RE.match(s):
        return "Некорректный адрес почты"
    return None


# ---------- письмо ----------
def build_message(to: str, subject: str, text: str, html: str | None = None,
                  photo: tuple[bytes, str] | None = None) -> EmailMessage:
    """Письмо с необязательной HTML-версией и inline-фото (Content-ID: <photo>)."""
    msg = EmailMessage()
    msg["From"] = _env("SMTP_FROM") or _env("SMTP_USER") or "svetofor@localhost"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="svetofor.local")
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    if photo:
        data, mime = photo
        if len(data) <= MAX_PHOTO_BYTES:
            maintype, _, subtype = (mime or "image/jpeg").partition("/")
            maintype, subtype = maintype or "image", subtype or "jpeg"
            name = "photo." + ({"image/png": "png", "image/gif": "gif"}.get(mime, "jpg"))
            target = msg.get_payload()[-1] if html else msg
            target.add_related(data, maintype=maintype, subtype=subtype, cid="<photo>",
                               filename=name, disposition="inline")
    return msg


def _server_reply(e: BaseException) -> str:
    """Ответ SMTP-сервера из исключения («550 5.7.1 Relay access denied» и т. п.);
    если серверного ответа нет — текст самого исключения (например, «No From: address specified»)."""
    code = getattr(e, "smtp_code", None)
    err = getattr(e, "smtp_error", None)
    if err is None and getattr(e, "recipients", None):
        err = next(iter(e.recipients.values()), None)  # SMTPRecipientsRefused: {адрес: (код, текст)}
        code = code or (err[0] if isinstance(err, tuple) and err else None)
        err = err[1] if isinstance(err, tuple) and len(err) > 1 else err
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    err = " ".join(str(err or "").split())
    if code and err:
        return f"{code} {err}"
    if err:
        return err
    if code:
        return f"код {code}"
    return " ".join(str(e).split())  # без кода и ответа: хотя бы текст исключения


def _tls_context(insecure: bool):
    """Контекст TLS; insecure=True — не проверять сертификат (самоподписанный во внутренней сети)."""
    ctx = ssl.create_default_context()
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class _NeedTls(Exception):
    """Внутренний сигнал: вход не удался без шифрования — повторяем через STARTTLS."""


def _deliver(s: dict, msg: EmailMessage, security: str, info: dict | None = None) -> None:
    """Одна попытка отправки с указанным режимом шифрования; ошибки — как есть (разбирает send_email)."""
    ctx = _tls_context(s["insecure"]) if security != "none" else None
    client = None
    try:
        if security == "ssl":
            client = smtplib.SMTP_SSL(s["host"], s["port"], timeout=s["timeout"], context=ctx)
        else:
            client = smtplib.SMTP(s["host"], s["port"], timeout=s["timeout"])
        if security == "starttls":
            client.starttls(context=ctx)

        def remember():  # что сервер объявил: пригодится в тексте ошибки
            if info is None:
                return
            feats = getattr(client, "esmtp_features", None) or {}
            info["auth"] = " ".join(str(feats.get("auth", "")).split())
            info["starttls"] = "starttls" in feats
            info["tried"] = f"{security} (порт {s['port']})"

        if s["user"]:
            try:
                client.login(s["user"], s["password"])
            except smtplib.SMTPAuthenticationError:
                remember()
                raise
            except smtplib.SMTPException as e:
                # многие серверы разрешают AUTH только внутри TLS: «No suitable authentication
                # method found» — не про пароль, а про то, что сервер не объявил способ входа
                remember()
                if (not s["explicit_security"] and security == "none" and info and info["starttls"]):
                    raise _NeedTls() from e
                raise
        remember()
        client.send_message(msg)
    finally:
        if client is not None:
            try:
                client.quit()
            except (smtplib.SMTPException, OSError):
                pass


def send_email(to: str, subject: str, text: str, html: str | None = None,
               photo: tuple[bytes, str] | None = None) -> None:
    """Синхронная отправка. Бросает NotifyError с понятным русским текстом (без секретов)."""
    s = smtp_settings()
    if s is None:
        raise NotifyError("Отправка почты не настроена (не задан SMTP_HOST)")
    msg = build_message(to, subject, text, html, photo)
    info: dict = {}
    try:
        try:
            _deliver(s, msg, s["security"], info)
        except _NeedTls:
            _deliver(s, msg, "starttls", info)  # сервер требует TLS перед входом — повторяем с шифрованием
    except smtplib.SMTPAuthenticationError as e:
        reply = _server_reply(e)
        raise NotifyError("SMTP-сервер отклонил логин или пароль отправителя"
                          + (f": {reply}" if reply else "")) from e
    except smtplib.SMTPRecipientsRefused as e:
        reply = _server_reply(e)
        raise NotifyError("SMTP-сервер отказался принять адрес получателя"
                          + (f": {reply}" if reply else "")) from e
    except smtplib.SMTPSenderRefused as e:
        reply = _server_reply(e)
        raise NotifyError("SMTP-сервер отклонил адрес отправителя (проверьте SMTP_FROM)"
                          + (f": {reply}" if reply else "")) from e
    except smtplib.SMTPNotSupportedError as e:
        raise NotifyError("SMTP-сервер не поддерживает запрошенный режим шифрования "
                          f"({s['security']}) — измените SMTP_SECURITY или порт") from e
    except smtplib.SMTPConnectError as e:
        reply = _server_reply(e)
        raise NotifyError("Не удалось подключиться к SMTP-серверу" + (f": {reply}" if reply else "")) from e
    except smtplib.SMTPServerDisconnected as e:
        raise NotifyError("SMTP-сервер разорвал соединение — проверьте SMTP_SECURITY "
                          f"({s['security']}) и порт {s['port']}") from e
    except (ssl.SSLError, ssl.CertificateError) as e:
        raise NotifyError(f"Ошибка TLS с SMTP-сервером: {e.__class__.__name__}. "
                          "Для самоподписанного сертификата задайте SMTP_INSECURE=1") from e
    except (smtplib.SMTPException, OSError) as e:
        reply = _server_reply(e)
        hint = ""
        if "authentication method" in reply.lower():  # сервер не объявил CRAM-MD5/PLAIN/LOGIN
            offered = info.get("auth") or "не объявлены"
            hint = (f" — сервер не предложил способ входа, который умеет приложение (предложено: {offered}). "
                    "Приложение умеет CRAM-MD5, PLAIN и LOGIN. Проверьте SMTP_SECURITY "
                    "(587 → starttls, 465 → ssl) и порт; если вход не нужен — очистите SMTP_USER")
        raise NotifyError("Не удалось отправить письмо"
                          + (f": {reply}" if reply else f": {e.__class__.__name__}") + hint) from e


class Sender:
    """Фоновая очередь отправки: письма уходят в отдельном потоке, ошибки только логируются."""

    def __init__(self):
        self._q: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="svetofor-notify-sender", daemon=True)
        self._thread.start()

    def submit(self, to: str, subject: str, text: str, html: str | None = None,
               photo: tuple[bytes, str] | None = None) -> None:
        self._q.put((to, subject, text, html, photo))

    def _run(self) -> None:
        while True:
            item = self._q.get()
            try:
                if item is None:
                    return
                send_email(*item)
            except NotifyError as e:
                log.error("notify: письмо не отправлено: %s", e)
            except Exception:  # посторонняя ошибка не должна останавливать рассылку
                log.exception("notify: неожиданная ошибка отправки письма")
            finally:
                self._q.task_done()

    def stop(self, timeout: float = 5.0) -> None:
        self._q.put(None)
        self._thread.join(timeout)


# ---------- ограничение частоты ----------
_sent: dict[int, list[float]] = {}
_sent_lock = threading.Lock()


def _allow(user_id: int, now: float | None = None) -> bool:
    """Скользящее окно 60 секунд на пользователя (лимит NOTIFY_MAX_PER_MINUTE)."""
    now = time.monotonic() if now is None else now
    limit = max_per_minute()
    with _sent_lock:
        times = [t for t in _sent.get(user_id, []) if now - t < 60.0]
        if len(times) >= limit:
            _sent[user_id] = times
            return False
        times.append(now)
        _sent[user_id] = times
        return True


def reset_rate_limiter() -> None:
    with _sent_lock:
        _sent.clear()


# ---------- текст письма ----------
_REASON_TEXT = {
    "monitor": "Проехал автомобиль, который есть в чёрном списке (камеры А).",
    "watch_in": "Проехал автомобиль из списка камеры.",
    "watch_out": "Проехал автомобиль, которого нет в отслеживаемом списке.",
}


def _subject(reason: str, plate: str, camera_name: str) -> str:
    if reason == "monitor":
        return f"Светофор: чёрный список — {plate}"
    if reason == "watch_in":
        return f"Светофор: номер из списка — {plate} · {camera_name}"
    return f"Светофор: номера нет в списке — {plate} · {camera_name}"


def _fmt_time(t: datetime | None) -> str:
    return t.strftime("%d.%m.%Y %H:%M:%S") if t else "—"


def _letter(reason: str, plate: str, camera_name: str, camera_id: str | None,
            event_time: datetime | None, has_photo: bool) -> tuple[str, str, str]:
    """Тема, plain-текст и простой HTML."""
    camera_name = camera_name or camera_id or "неизвестна"
    cam = f"{camera_name} ({camera_id})" if camera_id and camera_name != camera_id else camera_name
    subject = _subject(reason, plate, camera_name)
    lines = [_REASON_TEXT[reason], "", f"Номер: {plate}", f"Камера: {cam}", f"Время: {_fmt_time(event_time)}"]
    if has_photo:
        lines += ["", "Фото проезда прикреплено к письму."]
    text = "\n".join(lines)
    esc = html_mod.escape
    html = ["<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:14px\">",
            f"<p>{esc(_REASON_TEXT[reason])}</p>",
            f"<p><strong>Номер:</strong> {esc(plate)}<br>",
            f"<strong>Камера:</strong> {esc(cam)}<br>",
            f"<strong>Время:</strong> {esc(_fmt_time(event_time))}</p>"]
    if has_photo:
        html.append("<p>Фото проезда прикреплено к письму.</p>"
                    "<p><img src=\"cid:photo\" alt=\"Фото проезда\" style=\"max-width:640px\"></p>")
    html.append("</div>")
    return subject, text, "\n".join(html)


# ---------- тик рассылки ----------
def _camera_names() -> dict[str, str]:
    try:
        names = {c.id: c.name for c in cameras_cfg.configured()}
    except Exception:  # ошибка настройки камер не должна ломать рассылку
        log.exception("notify: не удалось прочитать настройку камер")
        names = {}
    for h in local.camera_history_list():
        names.setdefault(h["id"], h["name"])
    return names


def _event_photo(ev: dict) -> tuple[bytes, str] | None:
    """Фото события как (bytes, mime); URL не скачиваем, ошибки чтения не фатальны."""
    try:
        res = photos.read_image(ev.get("photo"), 0)
    except Exception:
        log.exception("notify: не удалось прочитать фото события %s", ev.get("id"))
        return None
    return res if isinstance(res, tuple) else None


def _b_periods() -> dict[str, list[tuple[datetime | None, datetime | None]]]:
    """Интервалы времени распознавания, когда камера была в роли Б."""
    out: dict[str, list[tuple[datetime | None, datetime | None]]] = {}
    for cam, start, end in local.role_intervals("B"):
        out.setdefault(cam, []).append((db.parse_time(start), db.parse_time(end)))
    return out


def _in_b(camera_id: str | None, event_time: datetime | None,
          periods: dict[str, list[tuple[datetime | None, datetime | None]]]) -> bool:
    if not camera_id or event_time is None:
        return False
    for start, end in periods.get(camera_id, []):
        if (start is None or event_time >= start) and (end is None or event_time < end):
            return True
    return False


def _reason(target: dict, camera_id: str, in_list: bool, monitor_ok: bool) -> str | None:
    if target["monitor"] and monitor_ok:
        return "monitor"
    w = target["watch"].get(camera_id)
    if not w:
        return None
    if w.get("in_list") and in_list:
        return "watch_in"
    if w.get("out_list") and not in_list:
        return "watch_out"
    return None


def _process(events: list[dict], targets: list[dict], sender) -> int:
    """Сопоставляет события с подписками и отправляет письма; возвращает число писем."""
    names = _camera_names()
    session = local.get_session()
    excluded: set[str] = set()
    blacklist: dict = {}
    periods: dict[str, list[tuple[datetime | None, datetime | None]]] = {}
    if session and session.get("active"):
        try:
            excluded = local.excluded_set()
            blacklist = service.load_blacklist(session, excluded)
            periods = _b_periods()
        except Exception:  # БД распознавания недоступна: шлём только по «Спискам камер»
            log.exception("notify: не удалось построить чёрный список — мониторинг пропущен")
            excluded, blacklist, periods = set(), {}, {}
    need_lists = any(t["watch"] for t in targets)
    lists: dict[str, set[str]] = {}

    def cam_list(camera_id: str) -> set[str]:
        if camera_id not in lists:
            lists[camera_id] = ({normalize_plate(p) for p in local.cam_list(camera_id)}
                                if need_lists else set())
        return lists[camera_id]

    edge = datetime.now() - timedelta(minutes=catchup_minutes())
    sent = skipped = 0
    for ev in events:
        try:
            plate = normalize_plate(ev.get("plate"))
            if not plate:
                continue
            if ev.get("event_time") and ev["event_time"] < edge:
                skipped += 1
                continue
            camera_id = ev.get("camera_id")
            event_time = ev.get("event_time")
            monitor_ok = bool(blacklist) and plate in blacklist and plate not in excluded \
                and _in_b(camera_id, event_time, periods)
            in_list = bool(camera_id) and plate in cam_list(camera_id)
            name = names.get(camera_id or "", camera_id or "")
            photo = None
            photo_checked = False
            for target in targets:
                reason = _reason(target, camera_id, in_list, monitor_ok)
                if not reason or not target.get("email"):
                    continue
                if not _allow(target["id"]):
                    log.warning("notify: лимит %d писем в минуту для «%s» — событие пропущено",
                                max_per_minute(), target["username"])
                    continue
                if not photo_checked:
                    photo, photo_checked = _event_photo(ev), True
                subject, text, html = _letter(reason, plate, name, camera_id, event_time, photo is not None)
                sender.submit(target["email"], subject, text, html, photo)
                sent += 1
        except Exception:  # одно битое событие не должно ломать весь тик
            log.exception("notify: ошибка обработки события %s", ev.get("id"))
    if skipped:
        log.info("notify: пропущено старых событий: %d (старше %d мин)", skipped, catchup_minutes())
    return sent


def poll_once(sender) -> int:
    """Один тик: новые события -> письма. sender — объект с submit(...) (в тестах — фейк)."""
    wm = local.meta_get(WATERMARK_KEY)
    if smtp_settings() is None:
        # рассылка выключена: двигаем водяной знак, чтобы после включения SMTP не слать накопленное
        mx = db.max_event_id() or 0
        try:
            mx = max(mx, int(wm or 0))
        except ValueError:
            pass
        local.meta_set(WATERMARK_KEY, str(mx))
        return 0
    if wm is None:
        local.meta_set(WATERMARK_KEY, str(db.max_event_id() or 0))
        return 0
    try:
        after = int(wm)
    except ValueError:
        local.meta_set(WATERMARK_KEY, str(db.max_event_id() or 0))
        return 0
    events = db.fetch_events_after(after, MAX_EVENTS_PER_TICK)
    if not events:
        return 0
    new_wm = after
    for e in events:
        try:
            new_wm = max(new_wm, int(e["id"]))
        except (TypeError, ValueError):
            log.warning("notify: нечисловой id события %r — добавьте числовой id в маппинг", e.get("id"))
    sent = 0
    try:
        targets = local.notify_targets()
        if targets:
            sent = _process(events, targets, sender)
    finally:
        local.meta_set(WATERMARK_KEY, str(new_wm))
    return sent


class Notifier:
    """Фоновый поток-опросчик: poll_once(sender) раз в NOTIFY_POLL_SECONDS."""

    def __init__(self, sender: Sender | None = None):
        self.sender = sender or Sender()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="svetofor-notify", daemon=True)

    def start(self) -> "Notifier":
        if not self._thread.is_alive():
            self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                poll_once(self.sender)
            except Exception:  # фоновая задача не должна валить приложение
                log.exception("notify: ошибка опроса событий")
            self._stop.wait(poll_seconds())

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        self.sender.stop(timeout)