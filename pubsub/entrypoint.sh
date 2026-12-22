#!/bin/sh
set -eu

PORT=8085
BASE="http://localhost:${PORT}/v1/projects/${PUBSUB_PROJECT_ID}"
MIN_BACKOFF="${PUBSUB_RETRY_MIN_BACKOFF_SECONDS:-10}"
MAX_BACKOFF="${PUBSUB_RETRY_MAX_BACKOFF_SECONDS:-600}"

fail() {
  echo "pubsub setup failed: $1" >&2
  exit 1
}

check_backoff() {
  case "$2" in
    0|[1-9]|[1-9][0-9]|[1-9][0-9][0-9]) ;;
    *) fail "$1='$2' is not whole seconds; set an integer from 0 to 600 without leading zeros" ;;
  esac
  [ "$2" -le 600 ] || fail "$1='$2' must be from 0 to 600 seconds"
}

check_backoff PUBSUB_RETRY_MIN_BACKOFF_SECONDS "$MIN_BACKOFF"
check_backoff PUBSUB_RETRY_MAX_BACKOFF_SECONDS "$MAX_BACKOFF"
[ "$MAX_BACKOFF" -ge "$MIN_BACKOFF" ] || fail "PUBSUB_RETRY_MAX_BACKOFF_SECONDS=$MAX_BACKOFF is below PUBSUB_RETRY_MIN_BACKOFF_SECONDS=$MIN_BACKOFF; raise the maximum"

RETRY_POLICY="{\"minimumBackoff\": \"${MIN_BACKOFF}s\", \"maximumBackoff\": \"${MAX_BACKOFF}s\"}"

gcloud beta emulators pubsub start --host-port="0.0.0.0:${PORT}" &
emulator=$!
trap 'kill "$emulator"' TERM INT

until curl -sf "http://localhost:${PORT}" >/dev/null; do sleep 1; done

request() {
  curl -s -o /dev/null -w '%{http_code}' -X "$1" "$2" -H 'Content-Type: application/json' -d "$3" || true
}

abort() {
  kill "$emulator"
  fail "$1"
}

status=$(request PUT "${BASE}/topics/${PUBSUB_TOPIC}" '{}')
case "$status" in
  200|409) ;;
  *) abort "creating topic ${PUBSUB_TOPIC} answered HTTP ${status}; check PUBSUB_PROJECT_ID and PUBSUB_TOPIC" ;;
esac

status=$(request PUT "${BASE}/subscriptions/${PUBSUB_SUBSCRIPTION}" \
  "{\"topic\": \"projects/${PUBSUB_PROJECT_ID}/topics/${PUBSUB_TOPIC}\", \"retryPolicy\": ${RETRY_POLICY}}")
case "$status" in
  200) ;;
  409)
    status=$(request PATCH "${BASE}/subscriptions/${PUBSUB_SUBSCRIPTION}" \
      "{\"subscription\": {\"retryPolicy\": ${RETRY_POLICY}}, \"updateMask\": \"retryPolicy\"}")
    [ "$status" = 200 ] || abort "applying the retry policy to subscription ${PUBSUB_SUBSCRIPTION} answered HTTP ${status}"
    ;;
  *) abort "creating subscription ${PUBSUB_SUBSCRIPTION} answered HTTP ${status}; check PUBSUB_SUBSCRIPTION and the topic" ;;
esac
echo "ready: topic=${PUBSUB_TOPIC} subscription=${PUBSUB_SUBSCRIPTION} min_backoff=${MIN_BACKOFF}s max_backoff=${MAX_BACKOFF}s"

wait "$emulator"
