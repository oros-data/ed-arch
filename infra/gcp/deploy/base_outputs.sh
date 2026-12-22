#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
lines=""
for pair in \
  PROJECT_ID=project_id \
  REGION=region \
  REGISTRY=artifact_registry_url \
  CLOUD_SQL_CONNECTION_NAME=cloud_sql_connection_name \
  DATABASE_NAME=database_name \
  MIGRATOR_SERVICE_ACCOUNT=migrator_service_account \
  PROCESSOR_DATABASE_USER=processor_database_user \
  REQUIRED_SECRET_IDS=required_secret_ids \
  SMOKE_TOKEN_SECRET_ID=smoke_token_secret_id
do
  if ! value=$(tofu -chdir=infra/gcp output -raw "${pair#*=}"); then
    echo "base_outputs: could not read the output ${pair#*=} of infra/gcp, see the tofu error above; infra/gcp must be initialized with its state bucket and applied, and a null output, such as the database outputs when cloud_sql is null, is missing from the state (see docs/deploy.md \"Deploying by hand\")" >&2
    exit 1
  fi
  lines="$lines${pair%%=*}=$value
"
done
printf '%s' "$lines"
