#!/bin/sh
set -eu
: "${CLOUD_SQL_CONNECTION_NAME:?set CLOUD_SQL_CONNECTION_NAME to the cloud_sql_connection_name output of infra/gcp}"
: "${MIGRATOR_SERVICE_ACCOUNT:?set MIGRATOR_SERVICE_ACCOUNT to the migrator_service_account output of infra/gcp}"
: "${DATABASE_NAME:?set DATABASE_NAME to the database_name output of infra/gcp}"
port="${PROXY_PORT:-5433}"
health_port="${PROXY_HEALTH_PORT:-9091}"
cloud-sql-proxy \
  --auto-iam-authn \
  --impersonate-service-account="$MIGRATOR_SERVICE_ACCOUNT" \
  --address=127.0.0.1 \
  --port="$port" \
  --health-check \
  --http-address=127.0.0.1 \
  --http-port="$health_port" \
  "$CLOUD_SQL_CONNECTION_NAME" &
proxy=$!
trap 'kill "$proxy" 2>/dev/null || true' EXIT INT TERM
tries=0
until curl -fsS "http://127.0.0.1:$health_port/startup" >/dev/null 2>&1; do
  tries=$((tries + 1))
  if [ "$tries" -ge 60 ] || ! kill -0 "$proxy" 2>/dev/null; then
    echo "with_migrator_proxy: cloud-sql-proxy did not start; check that you may impersonate $MIGRATOR_SERVICE_ACCOUNT (roles/iam.serviceAccountTokenCreator) and that $CLOUD_SQL_CONNECTION_NAME exists" >&2
    exit 1
  fi
  sleep 2
done
user=$(printf '%s' "${MIGRATOR_SERVICE_ACCOUNT%.gserviceaccount.com}" | sed 's/@/%40/')
DATABASE_URL="postgresql+psycopg://$user@127.0.0.1:$port/$DATABASE_NAME"
export DATABASE_URL
"$@"
