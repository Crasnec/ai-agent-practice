#!/usr/bin/env bash
set -euo pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="${LOCAL_DATA_DIR:-$KIT_DIR/local_data}"
PGDATA="$DATA_DIR/pgdata"
PGSOCK="${PGSOCK:-/tmp/instructor-poc-pgsock}"
PGLOG="$DATA_DIR/postgres.log"
PGPORT="${PGPORT:-5432}"
PGHOST="${PGHOST:-127.0.0.1}"
PGDB="${PGDATABASE:-instructor_poc}"
PG_APP_USER="${PG_APP_USER:-service_role}"

# Extract password from DATABASE_URL in environment or .env.local if PG_APP_PASSWORD is unset
if [ -z "${PG_APP_PASSWORD:-}" ]; then
  _DSN="${DATABASE_URL:-}"
  if [ -z "$_DSN" ] && [ -f "$KIT_DIR/.env.local" ]; then
    _DSN="$(grep -E '^DATABASE_URL=' "$KIT_DIR/.env.local" | head -n1 | cut -d= -f2-)"
  fi
  if [ -n "$_DSN" ]; then
    PG_APP_PASSWORD="$("$KIT_DIR/.venv/bin/python" -c 'import sys; from urllib.parse import urlparse, unquote; print(unquote(urlparse(sys.argv[1]).password or ""))' "$_DSN")"
  fi
fi
if [ -z "${PG_APP_PASSWORD:-}" ]; then
  echo "[pg] ERROR: PG_APP_PASSWORD (or DATABASE_URL with password in .env.local) must be set" >&2
  exit 1
fi

# Strictly validate SQL identifiers before use
if [[ ! "$PGDB" =~ ^[A-Za-z_][A-Za-z0-9_]{0,62}$ ]]; then
  echo "[pg] ERROR: invalid PGDATABASE identifier" >&2
  exit 1
fi
if [[ ! "$PG_APP_USER" =~ ^[A-Za-z_][A-Za-z0-9_]{0,62}$ ]]; then
  echo "[pg] ERROR: invalid PG_APP_USER identifier" >&2
  exit 1
fi

mkdir -p "$DATA_DIR" "$PGSOCK" "$DATA_DIR/storage"
chmod 700 "$PGSOCK"

write_hba() {
  cat > "$PGDATA/pg_hba.conf" <<'EOF'
# Local OS user via Unix socket (peer) + localhost TCP (scram-sha-256 only; no trust auth)
local   all             all                                     peer
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256
EOF
  chmod 600 "$PGDATA/pg_hba.conf"
}

if [ ! -f "$PGDATA/PG_VERSION" ]; then
  echo "[pg] Initializing PostgreSQL cluster in $PGDATA"
  initdb -D "$PGDATA" -E UTF8 --locale=C.UTF-8 --auth-local=peer --auth-host=scram-sha-256
  cat >> "$PGDATA/postgresql.conf" <<EOF

listen_addresses = '127.0.0.1'
port = $PGPORT
unix_socket_directories = '$PGSOCK'
password_encryption = 'scram-sha-256'
log_timezone = 'UTC'
timezone = 'UTC'
EOF
  write_hba
else
  # Enforce hardened pg_hba.conf on existing clusters as well
  if grep -qE '[[:space:]]trust([[:space:]]|$)' "$PGDATA/pg_hba.conf"; then
    echo "[pg] Hardening pg_hba.conf (peer + scram-sha-256)"
    write_hba
  fi
fi

if ! pg_ctl -D "$PGDATA" status >/dev/null 2>&1; then
  echo "[pg] Starting PostgreSQL on $PGHOST:$PGPORT"
  pg_ctl -D "$PGDATA" -l "$PGLOG" -o "-k $PGSOCK" start
else
  pg_ctl -D "$PGDATA" reload >/dev/null 2>&1 || true
fi

until pg_isready -h "$PGSOCK" -p "$PGPORT" >/dev/null 2>&1; do
  sleep 0.2
done

# Admin connections go over the Unix socket (peer auth); parameters bound via psql -v (no SQL string interpolation)
DB_EXISTS=$(psql -h "$PGSOCK" -p "$PGPORT" -d postgres -v ON_ERROR_STOP=1 -v db="$PGDB" -tA \
  <<< "select 1 from pg_database where datname = :'db'")
if [ "$DB_EXISTS" != "1" ]; then
  echo "[pg] Creating database $PGDB"
  createdb -h "$PGSOCK" -p "$PGPORT" "$PGDB"
fi

# Bootstrap roles, extensions schema, and permissions safely with psql variables + set_config (never echo password)
psql -q -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 \
  -v app_user="$PG_APP_USER" -v app_pass="$PG_APP_PASSWORD" <<'SQL'
\o /dev/null
select set_config('app.bootstrap_user', :'app_user', false);
select set_config('app.bootstrap_pass', :'app_pass', false);
\o

do $$
declare
  u text := current_setting('app.bootstrap_user');
  p text := current_setting('app.bootstrap_pass');
begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then
    create role anon nologin;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then
    create role authenticated nologin;
  end if;
  if not exists (select 1 from pg_roles where rolname = u) then
    execute format('create role %I login bypassrls password %L', u, p);
  else
    execute format('alter role %I login bypassrls password %L', u, p);
  end if;
end $$;

create schema if not exists extensions;
grant usage on schema public, extensions to :"app_user";
SQL

# Apply schema + migrations once (checked by existence of key objects)
HAS_CHUNKS=$(psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -tAc "select to_regclass('public.poc_chunks') is not null")
if [ "$HAS_CHUNKS" != "t" ]; then
  echo "[pg] Applying db/schema.sql"
  psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/schema.sql"
fi

HAS_DOCS=$(psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -tAc "select to_regclass('public.poc_documents') is not null")
if [ "$HAS_DOCS" != "t" ]; then
  echo "[pg] Applying 002_gate_c_documents.sql"
  psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/002_gate_c_documents.sql"
fi

HAS_MAT=$(psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -tAc "select exists (select 1 from information_schema.columns where table_schema='public' and table_name='poc_documents' and column_name='material')")
if [ "$HAS_MAT" != "t" ]; then
  echo "[pg] Applying 003_gate_c_material_metadata.sql"
  psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/003_gate_c_material_metadata.sql"
fi

HAS_PROV=$(psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -tAc "select exists (select 1 from information_schema.columns where table_schema='public' and table_name='poc_documents' and column_name='source_url')")
if [ "$HAS_PROV" != "t" ]; then
  echo "[pg] Applying 003_pdf_source_provenance.sql"
  psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/003_pdf_source_provenance.sql"
fi

HAS_AGENT=$(psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -tAc "select to_regclass('public.poc_agent_threads') is not null")
if [ "$HAS_AGENT" != "t" ]; then
  echo "[pg] Applying 004_gate_d_agent.sql"
  psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/004_gate_d_agent.sql"
fi

HAS_CRUD_TEST=$(psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -tAc "select to_regclass('public.crud_test') is not null")
if [ "$HAS_CRUD_TEST" != "t" ]; then
  echo "[pg] Applying 005_crud_test.sql"
  psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/005_crud_test.sql"
fi

echo "[pg] Verifying extensions:"
psql -h "$PGSOCK" -p "$PGPORT" -d "$PGDB" -c "select extname, extversion from pg_extension where extname in ('vector', 'pg_trgm') order by extname;"
echo "[pg] Ready: postgresql://$PG_APP_USER:***@${PGHOST}:${PGPORT}/${PGDB} (scram-sha-256)"
