#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
: "${PROCESSOR_DATABASE_USER:?set PROCESSOR_DATABASE_USER to the processor_database_user output of infra/gcp}"
infra/gcp/deploy/with_migrator_proxy.sh sh -c "alembic upgrade head && alembic check && python -m db.grants --role '$PROCESSOR_DATABASE_USER'"
