# Светофор — проверка номеров по чёрному списку

Система в реальном времени сопоставляет номера (ГРЗ), распознанные камерами въездных ворот (тип Б), с номерами, замеченными камерами опасной зоны (тип А, чёрный список за заданное окно). Результат — статус green / yellow / red, оператор подтверждает спорные (yellow) случаи.

## Архитектура

```
cameras.json -> ingest.py -> (процесс на камеру: ISAPI alertStream) -> БД распознавания (SQLite, WAL) -> FastAPI (app/) -> UI (static/)
                                 \-> data/photos/<stamp>_N.jpg  ---------------^
```

- `anpr_listener.py` — клиент камеры iFLOW (digest, alertStream, автопереподключение).
- `ingest.py` — читает `cameras.json`, на каждую включённую камеру запускает дочерний процесс и пишет события в таблицу `events`.
- `app/cameras.py` — чтение и проверка `cameras.json`.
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

## Камеры

Камеры задаются отдельным файлом `cameras.json` в корне проекта (путь можно изменить переменной `CAMERAS_FILE`). Файл содержит пароли и не попадает в git; образец — `cameras.example.json`.

```bash
cp cameras.example.json cameras.json    # и отредактировать
```

```json
{"cameras": [
  {"id": "CAM-103", "name": "Зона АЧС-1", "host": "192.168.1.3", "port": 80,
   "user": "admin", "password": "...", "enabled": true}
]}
```

- `id` (уникальный) и `host` обязательны; `name` по умолчанию равен `id`; `port` по умолчанию 80, `enabled` — true. `enabled: false` отключает приём событий (история остаётся доступной).
- Роли А/Б в файле не хранятся — оператор назначает их в интерфейсе.
- Если файла нет или он пуст, система запускается с пустым списком камер (в логе предупреждение, в интерфейсе — «Камеры не добавлены в cameras.json»). Ошибка в файле (нет `id`/`host`, повторяющийся `id`, неверный JSON) — бэкенд и ingest не стартуют и выводят понятное сообщение.
- Файл читается при старте: после правок перезапустите бэкенд и ingest.
- Бэкенд показывает только камеры из `cameras.json`; события других `camera_id` в БД игнорируются.

## Запуск

```bash
./run.sh            # бэкенд + UI + приём номеров с камер одной командой (порт: PORT=9000 ./run.sh)
```

`ingest.py` запускается самим приложением как дочерний процесс (по процессу на каждую включённую камеру) и останавливается вместе с ним; его лог идёт в ту же консоль. Отключить автозапуск: `INGEST_AUTOSTART=0`. Вручную по-прежнему можно: `.venv/bin/python ingest.py [--camera CAM-103]`.

Упавший дочерний процесс перезапускается через 5 с; Ctrl+C / SIGTERM останавливают ingest и все дочерние процессы. Пароль камеры в логи не пишется. Пустая БД событий (только схема) создаётся при первом старте бэкенда или ingest-а, если её нет; тестовых данных в проекте нет — список событий заполняется только реальными камерами.

UI: `http://<адрес-сервера>:8000/`.

## Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `RECOGNITION_DB_URL` | `sqlite:///data/recognition.db` | БД распознавания (ingest пишет, бэкенд читает) |
| `DB_TABLE`, `COL_ID`, `COL_PLATE`, `COL_TIME`, `COL_CAMERA` | `events`, `id`, `plate`, `event_time`, `camera_id` | маппинг схемы |
| `COL_PHOTO`, `COL_CONFIDENCE` | `photo`, пусто | опциональные колонки |
| `PHOTO_DIR` | `data/photos` | каталог картинок (ingest пишет, бэкенд читает) |
| `LOCAL_DB_PATH` | `data/local.db` | локальная БД бэкенда (сессия, журнал, исключения) |
| `FUZZY_THRESHOLD` | `0.80` | порог нечёткого совпадения |
| `HISTORY_LIMIT` | `1000` | максимум событий истории |
| `POLL_INTERVAL_SECONDS` | `7` | период опроса новых событий (5..10) |
| `CAMERAS_FILE` | `cameras.json` | путь к файлу камер |

Ingest сам выставляет `ANPR_SAVE_PICTURES=1` и `ANPR_SAVE_DIR=$PHOTO_DIR` (если не заданы).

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

`/etc/systemd/system/plates-ingest.service` (один сервис на все камеры из `cameras.json`; супервизор сам запускает и перезапускает процессы камер):

```ini
[Unit]
Description=Svetofor ingest
After=network.target

[Service]
WorkingDirectory=/opt/plates
EnvironmentFile=/opt/plates/.env
ExecStart=/opt/plates/.venv/bin/python ingest.py
Restart=always
User=plates

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now plates-backend plates-ingest
```

Права на `cameras.json` лучше ограничить (`chmod 600`, владелец — `plates`). После изменения файла: `sudo systemctl restart plates-backend plates-ingest`.

Откройте порт 8000 для нужной подсети (например `ufw allow from 192.168.1.0/24 to any port 8000`).

## Тесты

```bash
.venv/bin/python -m pytest -q
```

## Ограничения

- Реальной камеры при разработке не было: `anpr_listener.py` с настоящим потоком камеры и сохранение картинок через `ingest.py` проверены только юнит-тестами парсинга и супервизора (с подставными процессами).
- Авторизации в UI/API нет; предполагается закрытая локальная сеть. Оператор передаётся заголовком `X-Operator`.
- `ingest.py` пишет только в SQLite; чужие БД (PostgreSQL/MySQL) подключаются бэкенду только на чтение (см. `docs/DB_MAPPING.md`).
- Ingest не удаляет старые события и фото — очистку нужно настроить отдельно.
- Связь события с картинками — по метке времени получения (`stamp`); картинки приходят после XML, поэтому файл может появиться чуть позже строки в БД.
