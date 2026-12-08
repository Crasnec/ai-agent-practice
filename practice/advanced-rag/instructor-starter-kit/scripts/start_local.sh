#!/usr/bin/env bash
set -euo pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$KIT_DIR"

# Load local deployment env if present (do not override explicitly exported vars)
if [ -f "$KIT_DIR/.env.local" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$KIT_DIR/.env.local"
  set +a
fi

# 1. Start local PostgreSQL + pgvector + pg_trgm and apply migrations
bash "$KIT_DIR/scripts/init_local_pg.sh"

# 2. Seed bundled development corpus (idempotent)
"$KIT_DIR/.venv/bin/python" -c "from scripts.pg_adapters import seed_dev_corpus; print(seed_dev_corpus())"

# 3. Build Vite frontend if dist/ is missing
if [ ! -f "$KIT_DIR/dist/index.html" ]; then
  npm ci
  npm run build
fi

# 4. Run unified FastAPI + static server (defaults to loopback; set HOST=0.0.0.0 only behind a TLS reverse proxy)
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
echo "[web] Starting unified server on http://${HOST}:${PORT} (PostgreSQL + pgvector)"
exec "$KIT_DIR/.venv/bin/python" -m uvicorn server:app --host "$HOST" --port "$PORT" --workers 1
