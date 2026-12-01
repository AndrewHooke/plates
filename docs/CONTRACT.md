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

## Камеры (cameras.json, путь — env CAMERAS_FILE, образец — cameras.example.json в репозитории; сам файл в .gitignore)
`{"cameras":[{"id","name","host","port"=80,"user"="admin","password","enabled"=true}]}`; обязательны id и host, id уникальны, name по умолчанию = id.
Нет файла / пустой файл → камер нет (система стартует, в логе предупреждение). Ошибка в файле → бэкенд и ingest не стартуют с понятным сообщением.
Файл читается при старте (перечитывать без перезапуска не нужно). Роли А/Б в конфиге не хранятся — назначаются в UI.
Бэкенд показывает ТОЛЬКО камеры из конфига: события прочих `camera_id` не попадают в cameras, history, latest, blacklist, check, журнал, фото.
Ingest: `python ingest.py` — супервизор, по дочернему процессу `ingest.py --camera <id>` на каждую enabled-камеру; `camera_id` в БД = id из конфига.

## Локальная БД бэкенда (SQLite, LOCAL_DB_PATH, stdlib sqlite3 или SQLAlchemy)
session (одна активная), excluded(plate, excluded_at, camera_id, event_time, event_id),
journal(id INTEGER PK, source_event_id UNIQUE NULL, plate, camera_id, event_time, status, match JSON, confidence, manual, reviewed_by, reviewed_at, created_at).
Очистка (APScheduler раз в час + при старте): excluded и journal старше 30 дней.

## Константы / env
MAX_LOOKBACK_MINUTES=28800 (20 дней, жёсткая константа), FUZZY_THRESHOLD=0.80, HISTORY_LIMIT=1000, POLL_INTERVAL_SECONDS=7 (5..10).
Нормализация ГРЗ: strip, upper, убрать пробелы и '-', кириллические двойники (АВЕКМНОРСТУХ) → латиница (камера отдаёт номера латиницей). Применять и к данным из БД, и к вводу.
Грязный номер: len<8 или '_' / '?' в номере или confidence<0.75 (confidence в 0..1; если >1 делим на 100).
Статусы: green|yellow|red. Исключённые (excluded) → green. Точное совпадение с чёрным списком → red. Грязный + нечёткое ≥ порога (Levenshtein.normalized_similarity) → yellow с candidates. Иначе green.

## API (JSON). Ошибки: {"detail": "..."}; 409 — нет активной сессии; 503 — БД недоступна; 422 — валидация.
GET  /api/config → {poll_interval_seconds, max_lookback_minutes:28800, fuzzy_threshold, history_limit, expiry_days:20, cameras_configured: число камер в cameras.json}
GET  /api/health → {ok, db: true|false}
GET  /api/cameras?days=30 → [{id, name, host, last_seen, events_count}] — только камеры из cameras.json (без пароля); last_seen/events_count — по событиям за days, нет событий → null / 0; конфиг пуст → []
POST /api/session {cameras_a[], cameras_b[], lookback_minutes 1..28800} → {session_id, status:"active"}  (допустима одна пустая роль, но не обе; если А пуста — чёрный список строится по камерам, ранее бывшим в А; A,B не пересекаются и состоят только из камер из cameras.json — иначе 422; заменяет прежнюю)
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
- `GET /api/watch/cameras` → `{active:[...], archived:[...]}`; в каждой `id,name,events_count,last_seen,list_count`.
  `archived` — камеры, у которых есть события в БД, но которых уже нет в `cameras.json`.
- `GET /api/watch/{id}/list` → `{camera_id, plates}`; `PUT /api/watch/{id}/list {plates:[...]}` заменяет список
  (номера нормализуются, дубли убираются). Работает и для архивных камер.
- `GET /api/watch/{id}/events?limit=50&offset=0` → `{items:[{id,plate,time,in_list,photo_url}], has_more}`;
  `in_list` — точное совпадение нормализованного номера со списком камеры. Окно — 20 дней.

## Группа записи фиксируется моментом распознавания
Принадлежность записи группе А/Б определяется ролью камеры **на момент события** (таблица `role_log` в локальной БД,
пополняется при каждом запуске сессии). Если камеру переносят из А в Б, её прежние записи остаются в группе А
(чёрный список), а новые попадают в Б. События раньше первой записи журнала относятся к первой группе камеры.
