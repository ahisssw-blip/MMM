#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

python_bin="${PYTHON:-python3}"
tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/telegram-bot-quality.XXXXXX")"
trap 'rm -rf "$tmpdir"' EXIT

# Do not load any local dotenv file; all credentials below are test placeholders.
export PYTHON_DOTENV_DISABLED=1
export BOT_TOKEN='123456:TEST_ONLY_TOKEN'
export BOT_ADMIN_IDS='12345'
export BOT_OWNER_ID='12345'
export BOT_DATABASE_PATH="$tmpdir/bot-test.db"
export BOT_LOG_PATH="$tmpdir/bot-test.log"
export COVERAGE_FILE="$tmpdir/.coverage"
export PYTHONPYCACHEPREFIX="$tmpdir/pycache"
export RUFF_CACHE_DIR="$tmpdir/ruff-cache"
export TMPDIR="$tmpdir"

if ! "$python_bin" -c 'import pytest, pytest_cov, ruff' >/dev/null 2>&1; then
  printf 'Missing test tools in %s. Install the project dev dependencies first (pip install -e ".[dev]").\n' "$python_bin" >&2
  exit 2
fi

PYTHONPATH=. "$python_bin" -m pytest \
  --basetemp="$tmpdir/pytest" \
  -q --cov=handlers --cov=database --cov-branch --cov-report=term-missing
"$python_bin" -m ruff check .
"$python_bin" -m ruff format --check .
"$python_bin" -m compileall -q config.py database.py main.py locales.py handlers tests utils

if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git diff --check
else
  printf 'Skipping git diff --check: this folder is not a Git working tree.\n'
fi
