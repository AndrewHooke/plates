# Контракт «Светофор» (общий для бэкенда, ingest и фронтенда)

Стек: FastAPI + SQLAlchemy Core + rapidfuzz + APScheduler (бэкенд, пакет `app/`), vanilla HTML/JS (`static/`), ingest (`ingest.py`).
Все времена — наивное локальное время сервера, в API отдаются ISO-строкой `YYYY-MM-DDTHH:MM:SS`.

## БД распознавания (создаёт ingest.py; бэкенд только читает, режим READ-ONLY)
Таблица `events`: id INTEGER PK, plate TEXT, event_time TEXT 'YYYY-MM-DD HH:MM:SS', camera_id TEXT,
photo TEXT (имя файла в PHOTO_DIR, `<stamp>_0.jpg`; рядом могут лежать `_1.jpg`...), confidence REAL (0..1, NULL если нет),
direction TEXT, raw_plate TEXT. Индексы: по event_time, по (camera_id, event_time).
Колонки бэкенд берёт из env (маппинг): DB_TABLE, COL_ID, COL_PLATE, COL_TIME, COL_CAMERA, COL_PHOTO, COL_CONFIDENCE (опц.).
Фото: bytes (BLOB) | http(s)-URL | путь файла относительно PHOTO_DIR (защита от path traversal).
Время в запросах передаётся как строка 'YYYY-MM-DD HH:MM:SS' для sqlite, datetime для остальных диалектов.

## Камеры (таблица `cameras` в локальной БД; cameras.json — только разовый импорт)
Camera: `id` (неизменяем; при создании через API = название), `name`, `type` ('iflow'|'findface'), `host`, `port`=80, `user`='admin', `password`, `enabled`=true, `ff_camera_id` (только findface: id камеры на сервере FindFace Multi; host = адрес сервера). Для iflow — параметры самой камеры.
`cameras.load_cameras()` без пути читает таблицу (с разовым сидированием из cameras.json по флагу meta `cameras_seeded`); `cameras.load_cameras(path)` — разбор файла. Формат файла: `{"cameras":[{"id","name","type"="iflow","host","port"=80,"user"="admin","password","enabled"=true,"ff_camera_id"}]}`; обязательны id и host (для findface ещё ff_camera_id>0). Ошибка файла при сидировании → бэкенд/ingest не стартуют.
`cameras.configured()/configured_ids()` — кэш приложения, `cameras.reload()` после каждой мутации. Бэкенд показывает ТОЛЬКО настроенные камеры; события прочих `camera_id` (в т.ч. удалённых камер) не попадают в cameras, history, latest, blacklist, check, журнал; удалённые видны как «архивные» в `/api/watch`.
Ingest: `python ingest.py` — супервизор, по дочернему процессу на каждую enabled-камеру; `camera_id` в БД = id камеры.

## Аккаунты и авторизация
Таблицы local.db: `users(id, username UNIQUE NOCASE, password_hash, role admin|user, created_at, email)` (колонка `email` добавляется автоматической миграцией при старте, NULL/пусто — почта не задана), `auth_sessions(token_hash, user_id, created_at, expires_at)`, `meta(key,value)`, `notify_prefs(user_id, kind, camera_id)` — настройки уведомлений (см. «Уведомления на почту»).
Пароль: PBKDF2-SHA256 + соль; логин 3..32, пароль >= 6. Cookie `sv_session` (HttpOnly, SameSite=Lax, 30 дней), в БД только sha256 токена.
Все `/api/*` кроме `/api/auth/*` и `/api/health` требуют входа: без cookie 401 `{"detail":"Требуется вход"}`; admin-роуты — 403 `Только для администратора`.
- `GET /api/auth/state` → `{setup_required, user:{id,username,role}|null}` (без входа)
- `POST /api/auth/setup {username,password}` → `{id,username,role}` + cookie; только пока пользователей 0, иначе 409
- `POST /api/auth/login {username,password}` → `{id,username,role}` + cookie; 401 «Неверный логин или пароль»; 429 после 10 неудач за 5 минут (IP+логин)
- `POST /api/auth/logout`
- Bootstrap: env `ADMIN_USER`/`ADMIN_PASSWORD` при пустой таблице users; CLI: `tools/reset_password.py <логин> [--admin]`.
- `GET /api/admin/cameras` → `[{id,name,type,host,port,user,has_password,ff_camera_id,enabled}]` (пароль не отдаётся никогда)
- `POST /api/admin/cameras {name,type (обязателен),enabled,host,port,user,password,ff_camera_id}`; iflow: host обязателен, port 1..65535, пароль обязателен; findface: host + ff_camera_id>0, пара (host, ff_camera_id) уникальна; name среди активных уникально (409); id = name. Идентичность камеры = (name, type, host, ff_camera_id): POST точно такой же камеры, как удалённая (по снимку), возвращает её прежний id — история и списки номеров снова активны, снимок удаляется; иное подключение при совпадении id со снимком/активной/camera_id в БД событий без снимка → id «Название #2», #3… (name остаётся прежним; в URL id с «#» кодировать как %23)
- `PUT /api/admin/cameras/{id}` — пустой/отсутствующий password = оставить прежний; смена type → 422; `DELETE /api/admin/cameras/{id}` (события остаются, камера становится архивной; снимок подключения без пароля пишется в `camera_history(id,name,type,host,port,ff_camera_id,deleted_at)`; камера сразу убирается из активной сессии — cameras_a/b, пустая сессия удаляется, в журнале ролей роль 'N')
- `GET /api/admin/users` → `[{id,username,role,created_at,email}]`; `POST {username,password,role,email?}`; `PUT /{id} {password?,role?,email?}` (email необязателен; пустая строка очищает); `DELETE /{id}` — нельзя удалить себя, удалить/понизить последнего админа (409); смена пароля/удаление сбрасывают сессии пользователя.

## Профиль и уведомления на почту
Каждый пользователь сам задаёт себе email и набор писем; SMTP-сервер задаётся администратором в env (страниц настройки SMTP нет).
- `GET /api/me` → `{id, username, role, email, smtp_configured, notifications:{monitor:bool, watch:{camera_id:{in_list:bool, out_list:bool}}}}`
- `PUT /api/me {email}` — сохраняет адрес; пустая строка очищает
- `PUT /api/me/notifications {monitor:bool, watch:[{camera_id, in_list, out_list}]}` — заменяет настройки целиком; `monitor` — письма о проездах камер Б с номером из чёрного списка (камер А), работают только при активной сессии; `watch` — по камерам: `in_list` (номер есть в списке камеры), `out_list` (номера нет в списке). Можно не выбирать ничего.
- `POST /api/me/test-email` → письмо на свой адрес; 422 — почта не задана, 409 — SMTP не настроен, 502 — ошибка отправки.
Настройки хранятся в `notify_prefs(user_id, kind, camera_id)`: `kind` = `monitor` (без camera_id) | `in_list` | `out_list`.

Рассылка (`app/notify.py`, фоновая задача бэкенда): опрос БД распознавания по возрастающему id, позиция — watermark `notify_last_id` в `meta` локальной БД; на первом запуске watermark = текущий максимум, история не рассылается; события, пришедшие пока приложение было выключено, не рассылаются; повторов нет. Не более `NOTIFY_MAX_PER_MINUTE` писем на пользователя в минуту (лишние пропускаются, пишутся в лог). Фото вкладывается, только если файл есть локально в `PHOTO_DIR`; если в `photo` — URL, письмо уходит без вложения. SMTP не задан или email пуст — письма не отправляются.

## Локальная БД бэкенда (SQLite, LOCAL_DB_PATH, stdlib sqlite3 или SQLAlchemy)
session (одна активная), users, auth_sessions, cameras, meta, excluded(plate, excluded_at, camera_id, event_time, event_id), notify_prefs(user_id, kind, camera_id),
journal(id INTEGER PK, source_event_id UNIQUE NULL, plate, camera_id, event_time, status, match JSON, confidence, manual, reviewed_by, reviewed_at, created_at).
Очистка (APScheduler раз в час + при старте): excluded и journal старше 30 дней.

## Константы / env
MAX_LOOKBACK_MINUTES=28800 (20 дней, жёсткая константа), FUZZY_THRESHOLD=0.80, HISTORY_LIMIT=1000, POLL_INTERVAL_SECONDS=7 (5..10).
SMTP: SMTP_HOST (пусто — рассылка выключена), SMTP_PORT=25, SMTP_SECURITY (starttls|ssl|none; пусто — 465→ssl, 587→starttls, иначе none), SMTP_USER/SMTP_PASSWORD, SMTP_FROM (по умолчанию SMTP_USER или svetofor@localhost), SMTP_TIMEOUT=15, SMTP_INSECURE (1 — не проверять сертификат TLS). Если SMTP_SECURITY не задан и сервер объявляет STARTTLS, вход повторяется уже по TLS.
Уведомления: NOTIFY_POLL_SECONDS=10, NOTIFY_MAX_PER_MINUTE=20, NOTIFY_CATCHUP_MINUTES=15 (события старше — не рассылаются).
Нормализация ГРЗ: strip, upper, убрать пробелы и '-', кириллические двойники (АВЕКМНОРСТУХ) → латиница (камера отдаёт номера латиницей). Применять и к данным из БД, и к вводу.
Грязный номер: len<8 или '_' / '?' в номере или confidence<0.75 (confidence в 0..1; если >1 делим на 100).
Статусы: green|yellow|red. Исключённые (excluded) → green. Точное совпадение с чёрным списком → red. Грязный + нечёткое ≥ порога (Levenshtein.normalized_similarity) → yellow с candidates. Иначе green.

## API (JSON). Ошибки: {"detail": "..."}; 409 — нет активной сессии; 503 — БД недоступна; 422 — валидация.
GET  /api/config → {poll_interval_seconds, max_lookback_minutes:28800, fuzzy_threshold, history_limit, expiry_days:20, cameras_configured: число настроенных камер, smtp_configured: bool, notify_poll_seconds}
GET  /api/health → {ok, db: true|false}
GET  /api/cameras?days=30 → [{id, name, host, type, last_seen, events_count}] — только настроенные камеры (без пароля); last_seen/events_count — по событиям за days, нет событий → null / 0; конфиг пуст → []
POST /api/session {cameras_a[], cameras_b[], lookback_minutes 1..28800} → {session_id, status:"active"}  (допустима одна пустая роль, но не обе; если А пуста — чёрный список строится по камерам, ранее бывшим в А; A,B не пересекаются и состоят только из настроенных камер — иначе 422; заменяет прежнюю)
GET  /api/session/current → конфиг + created_at + active (404 если нет)
DELETE /api/session → {status:"stopped"}
GET  /api/blacklist → [{plate, camera_id, event_time, photo_url, event_id, days_remaining}]  (дедуп по номеру — самое свежее; без исключённых; окно = min(lookback, 20 дней); days_remaining = 20 - (now-event_time).days)
POST /api/blacklist/exclude {plate} → {plate, excluded_at};  DELETE /api/blacklist/exclude/{plate};  GET /api/blacklist/excluded → [{plate, excluded_at, camera_id, event_time}]
GET  /api/events/history?limit=20&offset=0 → страница событий камер Б за 20 дней, новые сверху (кнопка «Загрузить далее» берёт следующий offset); каждое проверяется и пишется в журнал
GET  /api/events/latest?since=ISO → события камер Б с event_time >= since (фронт дедуплицирует по id)
GET  /api/events?camera_id=CAM-106 → журнал (локальный)
Объект события: {id (journal), source_event_id, plate, camera_id, time (ISO), status, confidence, match:{matched_plate, matched_camera, matched_time, similarity, event_id, candidates:[{plate, camera_id, time, similarity, event_id}]}|null, manual, reviewed_by, reviewed_at, resolved:bool}
PATCH /api/events/{id}/resolve {verdict:"green"|"red"} → объект события (только для yellow, иначе 409). reviewed_by из заголовка X-Operator или "operator".
POST /api/check {plate, source_camera?} → {status, plate, matched_plate, matched_camera, matched_time, similarity, candidates, photo_urls}; пишется в журнал как manual.
GET  /api/photo/{event_id} → {url} | {base64, mime}   (event_id — id события в БД распознавания)
GET  /api/photo/{event_id}/image?n=0 → байты изображения (404 если нет)
Статика: `/` → static/index.html, `/static/*`.

## Списки камер (`/api/watch`, не зависит от сессии и ролей А/Б)

Уникальный идентификатор камеры — её `id`/название (то, что пишется в колонку камеры событий), не IP.
- `GET /api/watch/cameras` → `{active:[...], archived:[...]}`; в каждой `id,name,type,host,ff_camera_id,events_count,last_seen,list_count`; у archived ещё `deleted_at`. Архивные — camera_id из БД событий, которых нет среди активных; name/type/host/ff_camera_id/deleted_at берутся из снимка, а если снимка нет (удалена до его появления) — name=id, остальное null.
  `archived` — камеры, у которых есть события в БД, но которых уже нет в настройке камер (удалены).
- `GET /api/watch/{id}/list` → `{camera_id, plates}`; `PUT /api/watch/{id}/list {plates:[...]}` заменяет список
  (номера нормализуются, дубли убираются). Работает и для архивных камер.
- `GET /api/watch/{id}/events?limit=50&offset=0` → `{items:[{id,plate,time,in_list,photo_url}], has_more}`;
  `in_list` — точное совпадение нормализованного номера со списком камеры. Окно — 20 дней.

## Группа записи фиксируется моментом распознавания
Принадлежность записи группе А/Б определяется ролью камеры **на момент события** (таблица `role_log` в локальной БД,
пополняется при каждом запуске сессии). Если камеру переносят из А в Б, её прежние записи остаются в группе А
(чёрный список), а новые попадают в Б. События раньше первой записи журнала относятся к первой группе камеры.
