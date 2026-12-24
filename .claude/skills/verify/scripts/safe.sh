#!/bin/bash
# Run a command with none of this machine's real settings (live database,
# tokens, API keys), using a Python 3.12 set up for this repository.
#   .claude/skills/verify/scripts/safe.sh python -m pytest tests -q
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../../.." && pwd)"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/formanalyst-verify"
VENV="$CACHE/venv"
STAMP="$VENV/.ready"
if [ ! -f "$STAMP" ] || [ "$ROOT/requirements.txt" -nt "$STAMP" ]; then
  echo "Setting up Python 3.12 (first run only, a few minutes)..." >&2
  mkdir -p "$CACHE"
  [ -x "$VENV/bin/python" ] || python3.12 -m venv "$VENV"
  "$VENV/bin/pip" install -q -r "$ROOT/requirements.txt" pytest >&2
  touch "$STAMP"
fi
mkdir -p "$CACHE/home"
exec env -i PATH="$VENV/bin:$PATH" HOME="$CACHE/home" LANG=C.UTF-8 \
  PYTHONDONTWRITEBYTECODE=1 NODE_PATH="${NODE_PATH:-}" \
  DATABASE_URL="sqlite:///:memory:" PUNTINGFORM_API_KEY=test-key SECRET_KEY=test-secret-key "$@"
