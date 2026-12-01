# Исследование БД и маппинг колонок (Блок 1 ТЗ)

Готовой БД распознавания у заказчика нет, поэтому схему создаёт `ingest.py` (SQLite, режим WAL).
Ниже — результаты «разведки» для этой схемы. Для любой другой БД разведку делает
`python tools/explore_db.py <db_url>` (только чтение).

## Результаты по пунктам Блока 1

| Вопрос ТЗ | Ответ для нашей схемы |
|---|---|
| Таблица событий | `events` |
| Колонка номера | `plate` (нормализованный), исходная строка камеры — `raw_plate` |
| Колонка времени | `event_time`, TEXT `YYYY-MM-DD HH:MM:SS`, наивное локальное время; берётся из XML `dateTime` камеры (с таймзоной приводится к локальному), при ошибке разбора — время получения |
| Колонка камеры | `camera_id` — `id` камеры из `cameras.json` |
| Хранение фото | в БД — имя файла `<stamp>_0.jpg` относительно `PHOTO_DIR` (не BLOB); другие кадры события лежат рядом (`_1.jpg`...) |
| Формат ГРЗ | латиница, верхний регистр, без пробелов и `-`; кириллические двойники АВЕКМНОРСТУХ заменены на латиницу; нечитаемые символы камеры (`_`, `?`) сохраняются |
| Объём, индексы | растёт по числу проездов; индексы `ix_events_time(event_time)` и `ix_events_cam_time(camera_id, event_time)` |
| Confidence | `confidence` REAL 0..1 (из `confidenceLevel` 0..100, делится на 100); NULL, если камера не прислала |

Дополнительно: `direction` (направление из XML), `raw_plate`.
Пустые номера и `unknown` в БД не пишутся.

Реальных данных с камеры в этой работе не было (камеры нет) — формат XML/полей проверен только
на синтетических событиях и юнит-тестах; на реальной камере стоит один раз прогнать
`tools/explore_db.py` по накопленной БД и убедиться, что маппинг верный.

## Маппинг колонок -> env

| Внутреннее понятие | Переменная | Значение для нашей схемы | Обязательна |
|---|---|---|---|
| Строка подключения | `RECOGNITION_DB_URL` | `sqlite:///data/recognition.db` | да |
| Таблица | `DB_TABLE` | `events` | да |
| ID события | `COL_ID` | `id` | да |
| Номер | `COL_PLATE` | `plate` | да |
| Время | `COL_TIME` | `event_time` | да |
| Камера | `COL_CAMERA` | `camera_id` | да |
| Фото (BLOB / URL / путь) | `COL_PHOTO` | `photo` | нет |
| Уверенность | `COL_CONFIDENCE` | `confidence` | нет |
| Каталог фото | `PHOTO_DIR` | `data/photos` | да, если фото — пути |

Камеры берутся из `cameras.json`, а не из БД: значения колонки камеры в чужой БД должны совпадать с `id` в `cameras.json`, иначе события таких камер не показываются.

Если `confidence` в чужой БД хранится в 0..100, бэкенд делит значения >1 на 100 (см. CONTRACT.md).

## Подключение чужой БД

1. Выполнить `python tools/explore_db.py <url>` и скопировать выведенный блок env-маппинга в `.env`.
2. Для разведки и для бэкенда использовать отдельного пользователя только с `SELECT` на таблицу событий.
3. Драйверы (ставятся в `.venv`):
   - PostgreSQL: `pip install psycopg2-binary`, URL `postgresql+psycopg2://user:pass@host:5432/db`
   - MySQL/MariaDB: `pip install pymysql`, URL `mysql+pymysql://user:pass@host:3306/db`
4. Пример read-only пользователя (PostgreSQL):
   ```sql
   CREATE ROLE plates_ro LOGIN PASSWORD '***';
   GRANT CONNECT ON DATABASE recdb TO plates_ro;
   GRANT USAGE ON SCHEMA public TO plates_ro;
   GRANT SELECT ON events TO plates_ro;
   ```
   MySQL: `CREATE USER 'plates_ro'@'%' IDENTIFIED BY '***'; GRANT SELECT ON recdb.events TO 'plates_ro'@'%';`
5. Если фото — пути, смонтировать каталог на сервер и указать его в `PHOTO_DIR`; если URL или BLOB — `PHOTO_DIR` не нужен.
6. Индексы по времени и `(camera, время)` желательны; без них выборки за 20 дней будут медленными (разведка это покажет).
7. `ingest.py` пишет только в SQLite; для чужой БД ingest не используется.
