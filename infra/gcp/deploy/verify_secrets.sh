#!/bin/sh
set -eu
: "${PROJECT_ID:?set PROJECT_ID to the Google Cloud project id}"
: "${REQUIRED_SECRET_IDS:?set REQUIRED_SECRET_IDS to the comma-separated required_secret_ids output of infra/gcp}"
missing=""
for secret in $(printf '%s' "$REQUIRED_SECRET_IDS" | tr ',' ' '); do
  version=$(gcloud secrets versions list "$secret" --project "$PROJECT_ID" --filter="state=ENABLED" --limit=1 --format="value(name)")
  if [ -z "$version" ]; then
    missing="$missing $secret"
  else
    echo "verify_secrets: $secret has an enabled version"
  fi
done
if [ -n "$missing" ]; then
  for secret in $missing; do
    echo "verify_secrets: $secret has no enabled version; add its value with: gcloud secrets versions add $secret --project $PROJECT_ID --data-file=- (see docs/deploy.md \"Secrets to add\")" >&2
  done
  exit 1
fi
