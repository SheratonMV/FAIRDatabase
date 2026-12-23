#!/usr/bin/env bash
# Run tests/realdb against a THROWAWAY Postgres. Never touches your stack:
# own container name, own localhost port, data in memory only (--tmpfs),
# container removed on exit. Same image as backend/docker-compose.yml.
#
#   backend/tests/realdb/run_tempdb_tests.sh [extra pytest args]
#   KEEP_TEMPDB=1 ...   leave the container running afterwards for inspection
set -euo pipefail

BACKEND="$(cd "$(dirname "$0")/../.." && pwd)"
REPO="$(cd "$BACKEND/.." && pwd)"
NAME="${TEMPDB_NAME:-fd-tempdb-test}"
PORT="${TEMPDB_PORT:-55439}"
IMAGE="$(grep -m1 -o 'supabase/postgres:[0-9.]*' "$BACKEND/docker-compose.yml")"
PW="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"

if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
  echo "container $NAME already exists; remove it or set TEMPDB_NAME" >&2; exit 1
fi
if ss -ltn 2>/dev/null | grep -q ":$PORT "; then
  echo "port $PORT is in use; set TEMPDB_PORT" >&2; exit 1
fi

cleanup() { [ "${KEEP_TEMPDB:-0}" = 1 ] || docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --rm --name "$NAME" -p "127.0.0.1:$PORT:5432" \
  --tmpfs /var/lib/postgresql/data:rw -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null
for _ in $(seq 1 60); do
  docker exec "$NAME" pg_isready -U postgres -h localhost >/dev/null 2>&1 && break; sleep 2
done
sleep 5  # the image runs its own init scripts after first accepting connections

psql_as() {  # psql_as <role> <file>
  docker cp "$2" "$NAME:/tmp/apply.sql"
  docker exec -e PGPASSWORD="$PW" "$NAME" \
    psql -h localhost -U "$1" -d postgres -v ON_ERROR_STOP=1 -q -f /tmp/apply.sql
}

# Same order as production: core schema as supabase_admin, hand it to postgres,
# then kernel + plugin SQL as postgres (as the plugin loader does at boot).
OWNERSHIP="$(mktemp)"
awk '/^cat > "\$VOLUMES_DIR\/db\/fd_ownership.sql" << .SQLEOF.$/{f=1;next} /^SQLEOF$/{f=0} f' \
  "$REPO/scripts/bootstrap.sh" > "$OWNERSHIP"
psql_as supabase_admin "$BACKEND/migrate_schema.sql"
psql_as supabase_admin "$BACKEND/rbac_schema.sql"
psql_as supabase_admin "$OWNERSHIP"
rm -f "$OWNERSHIP"
for f in "$BACKEND"/kernel/sql/*.sql "$BACKEND"/plugins/sensitive/sql/001_schema.sql; do
  [ -f "$f" ] && psql_as postgres "$f"  # the sensitive plugin may not be present yet
done
MARKER="$(mktemp)"
echo "CREATE TABLE public.fd_tempdb_marker (created_at timestamptz DEFAULT now());
GRANT SELECT ON public.fd_tempdb_marker TO postgres;" > "$MARKER"
psql_as supabase_admin "$MARKER"
rm -f "$MARKER"

cd "$BACKEND"
# shellcheck disable=SC1091
source venv/bin/activate
export PYTHONPATH="$BACKEND:$REPO"
export FD_TEMPDB_DSN="postgresql://postgres:$PW@127.0.0.1:$PORT/postgres"
export FD_TEMPDB_ADMIN_DSN="postgresql://supabase_admin:$PW@127.0.0.1:$PORT/postgres"
pytest tests/realdb -v -s -p no:cacheprovider "$@"
