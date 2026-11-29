# Светофор — проверка номеров по чёрному списку

Система в реальном времени сопоставляет номера (ГРЗ), распознанные камерами въездных ворот (тип Б), с номерами, замеченными камерами опасной зоны (тип А, чёрный список за заданное окно). Результат — статус green / yellow / red, оператор подтверждает спорные (yellow) случаи.

## Архитектура

```
камера (ISAPI alertStream) -> ingest.py -> БД распознавания (SQLite, WAL) -> FastAPI (app/) -> UI (static/)
                                 \-> data/photos/<stamp>_N.jpg  ---------------^
```

- `anpr_listener.py` — клиент камеры iFLOW (digest, alertStream, автопереподключение).
- `ingest.py` — пишет события в таблицу `events`; `--demo` — генерация данных без камеры.
- `app/` — бэкенд (читает БД распознавания только на чтение, свои данные хранит в `LOCAL_DB_PATH`).
- `static/` — веб-интерфейс, отдаётся бэкендом на `/`.
- `tools/explore_db.py` — разведка схемы чужой БД; `docs/DB_MAPPING.md` — маппинг; `docs/CONTRACT.md` — контракт API.

## Установка

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env     # и отредактировать
```

Переменные из `.env` нужно экспортировать в окружение процесса (`set -a; . ./.env; set +a`) либо задавать через `EnvironmentFile` в systemd. `ingest.py` сам `.env` не читает.

## Запуск

```bash
# 1. сбор событий с камеры (нужен CAMERA_PASSWORD)
CAMERA_HOST=192.168.1.3 CAMERA_PASSWORD=*** CAMERA_ID=CAM-103 .venv/bin/python ingest.py

# 1б. либо демо без камеры (БД data/recognition.db, камеры CAM-103..CAM-107, история ~6 дней + новые события каждые 3-9 с)
.venv/bin/python ingest.py --demo
.venv/bin/python ingest.py --demo --seed-only    # только история и выход

# 2. бэкенд + UI
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

UI: `http://<адрес-сервера>:8000/`.

## Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `RECOGNITION_DB_URL` | `sqlite:///data/recognition.db` | БД распознавания (ingest пишет, бэкенд читает) |
| `DB_TABLE`, `COL_ID`, `COL_PLATE`, `COL_TIME`, `COL_CAMERA` | `events`, `id`, `plate`, `event_time`, `camera_id` | маппинг схемы |
| `COL_PHOTO`, `COL_CONFIDENCE`, `COL_CAMERA_NAME` | `photo`, `confidence`, пусто | опциональные колонки |
| `PHOTO_DIR` | `data/photos` | каталог картинок (ingest пишет, бэкенд читает) |
| `LOCAL_DB_PATH` | `data/local.db` | локальная БД бэкенда (сессия, журнал, исключения) |
| `FUZZY_THRESHOLD` | `0.80` | порог нечёткого совпадения |
| `HISTORY_LIMIT` | `1000` | максимум событий истории |
| `POLL_INTERVAL_SECONDS` | `7` | период опроса новых событий (5..10) |
| `CAMERA_NAMES` | — | JSON «id -> человекочитаемое имя» |
| `CAMERA_HOST`, `CAMERA_USER`, `CAMERA_PASSWORD` | `192.168.1.3`, `admin`, пусто | доступ ingest к камере |
| `CAMERA_ID` | `CAM-<последний октет CAMERA_HOST>` | идентификатор камеры в БД |

Ingest сам выставляет `ANPR_SAVE_PICTURES=1` и `ANPR_SAVE_DIR=$PHOTO_DIR` (если не заданы).

## Несколько камер

Один процесс `ingest.py` слушает одну камеру. Для нескольких — несколько процессов с разными `CAMERA_HOST`, `CAMERA_PASSWORD` и `CAMERA_ID` (одна и та же БД и `PHOTO_DIR`; SQLite в режиме WAL допускает параллельную запись нескольких процессов). Типы А/Б назначаются в UI при создании сессии.

## Развёртывание в локальной сети

Пример `/etc/systemd/system/plates-backend.service` (путь `/opt/plates` — пример):

```ini
[Unit]
Description=Svetofor backend
After=network.target

[Service]
WorkingDirectory=/opt/plates
EnvironmentFile=/opt/plates/.env
ExecStart=/opt/plates/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
Restart=always
User=plates

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/plates-ingest@.service` (экземпляр на камеру; для каждой — файл `/opt/plates/cameras/<имя>.env` с `CAMERA_HOST`, `CAMERA_PASSWORD`, `CAMERA_ID`):

```ini
[Unit]
Description=Svetofor ingest (%i)
After=network.target

[Service]
WorkingDirectory=/opt/plates
EnvironmentFile=/opt/plates/.env
EnvironmentFile=/opt/plates/cameras/%i.env
ExecStart=/opt/plates/.venv/bin/python ingest.py
Restart=always
User=plates

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now plates-backend plates-ingest@cam103 plates-ingest@cam104
```

Откройте порт 8000 для нужной подсети (например `ufw allow from 192.168.1.0/24 to any port 8000`).

## Тесты

```bash
.venv/bin/python -m pytest -q
```

## Ограничения

- Реальной камеры при разработке не было: `anpr_listener.py` с настоящим потоком камеры и сохранение картинок через `ingest.py` проверены только юнит-тестами парсинга и демо-режимом (демо не создаёт фото).
- Авторизации в UI/API нет; предполагается закрытая локальная сеть. Оператор передаётся заголовком `X-Operator`.
- `ingest.py` пишет только в SQLite; чужие БД (PostgreSQL/MySQL) подключаются бэкенду только на чтение (см. `docs/DB_MAPPING.md`).
- Ingest не удаляет старые события и фото — очистку нужно настроить отдельно.
- Связь события с картинками — по метке времени получения (`stamp`); картинки приходят после XML, поэтому файл может появиться чуть позже строки в БД.
