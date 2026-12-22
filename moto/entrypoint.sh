#!/bin/sh
set -eu

PORT=5000

fail() {
  echo "aws setup failed: $1" >&2
  exit 1
}

case "${SQS_VISIBILITY_TIMEOUT_SECONDS:-30}" in
  0|[1-9]|[1-9][0-9]|[1-9][0-9][0-9]|[1-9][0-9][0-9][0-9]|[1-9][0-9][0-9][0-9][0-9]) ;;
  *) fail "SQS_VISIBILITY_TIMEOUT_SECONDS='${SQS_VISIBILITY_TIMEOUT_SECONDS}' is not whole seconds; set an integer from 0 to 43200 without leading zeros" ;;
esac
[ "${SQS_VISIBILITY_TIMEOUT_SECONDS:-30}" -le 43200 ] || fail "SQS_VISIBILITY_TIMEOUT_SECONDS=${SQS_VISIBILITY_TIMEOUT_SECONDS} must be from 0 to 43200 seconds"

case "${SQS_MAX_RECEIVE_COUNT:-100}" in
  [5-9]|[1-9][0-9]|[1-9][0-9][0-9]|1000) ;;
  *) fail "SQS_MAX_RECEIVE_COUNT='${SQS_MAX_RECEIVE_COUNT}' must be a whole number from 5 to 1000, as sqs_max_receive_count in infra/aws" ;;
esac

moto_server -H 0.0.0.0 -p "$PORT" &
server=$!
trap 'kill "$server"' TERM INT

until curl -sf "http://localhost:${PORT}/moto-api/" >/dev/null; do sleep 1; done

if ! python /setup/bootstrap.py; then
  kill "$server"
  exit 1
fi

wait "$server"
