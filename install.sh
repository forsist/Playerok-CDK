#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"

if [[ -x venv/bin/python ]]; then
    py=venv/bin/python
elif command -v python3.12 >/dev/null 2>&1; then
    py=python3.12
else
    py=python3
fi

if ! "$py" -c 'import sys; sys.exit(sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12))'; then
    echo "Для этой сборки нужен CPython 3.12. Проверьте версию Python и окружение venv." >&2
    exit 1
fi

if [[ ! -x venv/bin/python ]]; then
    echo "Создаю виртуальное окружение..."
    "$py" -m venv venv
fi
echo "Устанавливаю зависимости Playerok CDX..."
venv/bin/python -m pip install -r requirements.txt
echo "Установка завершена."
if [[ "${1:-}" != "--no-start" ]]; then
    exec bash ./start.sh
fi
