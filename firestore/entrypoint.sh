#!/bin/sh
# Import previous data when present (first start has nothing to import) and
# export on graceful shutdown so the /data volume survives restarts.
set -eu

# The emulator replaces the export dir on exit, which a volume mount point forbids.
mkdir -p /data/export

ARGS="--project ${FIRESTORE_PROJECT_ID:-demo-edarch} --only firestore --export-on-exit /data/export"
if [ -f /data/export/firebase-export-metadata.json ]; then
  ARGS="$ARGS --import /data/export"
fi

# shellcheck disable=SC2086
exec firebase emulators:start $ARGS
