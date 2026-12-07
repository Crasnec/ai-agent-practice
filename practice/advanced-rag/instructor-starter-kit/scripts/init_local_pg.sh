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
PG_APP_PASSWORD="${PG_APP_PASSWORD:-poc_local_dev}"

mkdir -p "$DATA_DIR" "$PGSOCK" "$DATA_DIR/storage"

if [ ! -f "$PGDATA/PG_VERSION" ]; then
  echo "[pg] Initializing PostgreSQL cluster in $PGDATA"
  initdb -D "$PGDATA" -E UTF8 --locale=C.UTF-8 -A trust
  cat >> "$PGDATA/postgresql.conf" <<EOF

listen_addresses = '127.0.0.1'
port = $PGPORT
unix_socket_directories = '$PGSOCK'
log_timezone = 'UTC'
timezone = 'UTC'
EOF
fi

if ! pg_ctl -D "$PGDATA" status >/dev/null 2>&1; then
  echo "[pg] Starting PostgreSQL on $PGHOST:$PGPORT"
  pg_ctl -D "$PGDATA" -l "$PGLOG" -o "-k $PGSOCK" start
fi

until pg_isready -h "$PGHOST" -p "$PGPORT" >/dev/null 2>&1; do
  sleep 0.2
done

# Create database if missing
if ! psql -h "$PGHOST" -p "$PGPORT" -d postgres -tAc "select 1 from pg_database where datname = '$PGDB'" | grep -q 1; then
  echo "[pg] Creating database $PGDB"
  createdb -h "$PGHOST" -p "$PGPORT" "$PGDB"
fi

# Bootstrap roles, extensions schema, and permissions (idempotent)
psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 <<SQL
do \$\$
begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then
    create role anon nologin;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then
    create role authenticated nologin;
  end if;
  if not exists (select 1 from pg_roles where rolname = '$PG_APP_USER') then
    execute format('create role %I login bypassrls password %L', '$PG_APP_USER', '$PG_APP_PASSWORD');
  else
    execute format('alter role %I login bypassrls password %L', '$PG_APP_USER', '$PG_APP_PASSWORD');
  end if;
end \$\$;

create schema if not exists extensions;
grant usage on schema public, extensions to "$PG_APP_USER";
SQL

# Apply schema + migrations once (checked by existence of key objects)
HAS_CHUNKS=$(psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -tAc "select to_regclass('public.poc_chunks') is not null")
if [ "$HAS_CHUNKS" != "t" ]; then
  echo "[pg] Applying db/schema.sql"
  psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/schema.sql"
fi

HAS_DOCS=$(psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -tAc "select to_regclass('public.poc_documents') is not null")
if [ "$HAS_DOCS" != "t" ]; then
  echo "[pg] Applying 002_gate_c_documents.sql"
  psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/002_gate_c_documents.sql"
fi

HAS_MAT=$(psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -tAc "select exists (select 1 from information_schema.columns where table_schema='public' and table_name='poc_documents' and column_name='material')")
if [ "$HAS_MAT" != "t" ]; then
  echo "[pg] Applying 003_gate_c_material_metadata.sql"
  psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/003_gate_c_material_metadata.sql"
fi

HAS_PROV=$(psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -tAc "select exists (select 1 from information_schema.columns where table_schema='public' and table_name='poc_documents' and column_name='source_url')")
if [ "$HAS_PROV" != "t" ]; then
  echo "[pg] Applying 003_pdf_source_provenance.sql"
  psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/003_pdf_source_provenance.sql"
fi

HAS_AGENT=$(psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -tAc "select to_regclass('public.poc_agent_threads') is not null")
if [ "$HAS_AGENT" != "t" ]; then
  echo "[pg] Applying 004_gate_d_agent.sql"
  psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -v ON_ERROR_STOP=1 -f "$KIT_DIR/db/migrations/004_gate_d_agent.sql"
fi

echo "[pg] Verifying extensions and tables:"
psql -h "$PGHOST" -p "$PGPORT" -d "$PGDB" -c "select extname, extversion from pg_extension where extname in ('vector', 'pg_trgm') order by extname;"
echo "[pg] Ready: postgresql://$PG_APP_USER:***@${PGHOST}:${PGPORT}/${PGDB}"
