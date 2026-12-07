#!/usr/bin/env bash
set -euo pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$KIT_DIR"

# 1. Start local PostgreSQL + pgvector + pg_trgm and apply migrations
bash "$KIT_DIR/scripts/init_local_pg.sh"

# 2. Seed bundled development corpus (idempotent)
"$KIT_DIR/.venv/bin/python" -c "from scripts.pg_adapters import seed_dev_corpus; print(seed_dev_corpus())"

# 3. Build Vite frontend if dist/ is missing
if [ ! -f "$KIT_DIR/dist/index.html" ]; then
  npm ci
  npm run build
fi

# 4. Run unified FastAPI + static server
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"
echo "[web] Starting unified server on http://${HOST}:${PORT} (PostgreSQL + pgvector)"
exec "$KIT_DIR/.venv/bin/python" -m uvicorn server:app --host "$HOST" --port "$PORT" --workers 1
