#!/usr/bin/env bash
# Единый запуск: бэкенд + интерфейс + приём номеров с камер (ingest стартует сам).
#   ./run.sh              — http://0.0.0.0:8000
#   PORT=9000 ./run.sh    — другой порт
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "Создаю виртуальное окружение..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
if [ -f .env ]; then set -a; . ./.env; set +a; fi
[ -f cameras.json ] || echo "ВНИМАНИЕ: нет cameras.json (образец: cameras.example.json) — камер не будет."

exec .venv/bin/uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}"
