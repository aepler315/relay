#!/bin/sh
set -eu

CDPATH='' cd -- "$(dirname -- "$0")"

if [ -x .venv/bin/python ]; then
    python=.venv/bin/python
elif [ -x .venv/Scripts/python.exe ]; then
    python=.venv/Scripts/python.exe
else
    python=python
fi

"$python" -m ruff check .
"$python" -m ruff format --check .
"$python" -m mypy --strict relay tests
"$python" -m pytest
