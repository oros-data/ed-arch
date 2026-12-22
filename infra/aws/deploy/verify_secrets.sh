#!/bin/sh
set -eu
: "${AWS_REGION:?set AWS_REGION to the region infra/aws was applied in}"
: "${REQUIRED_SECRET_ARNS:?set REQUIRED_SECRET_ARNS to the comma-separated required_secret_arns output of infra/aws}"
missing=""
for secret in $(printf '%s' "$REQUIRED_SECRET_ARNS" | tr ',' ' '); do
  current=$(aws secretsmanager list-secret-version-ids --secret-id "$secret" --region "$AWS_REGION" \
    --query "length(Versions[?contains(VersionStages, 'AWSCURRENT')])" --output text)
  if [ "$current" = "0" ]; then
    missing="$missing $secret"
  else
    echo "verify_secrets: $secret has a current version"
  fi
done
if [ -n "$missing" ]; then
  for secret in $missing; do
    echo "verify_secrets: $secret has no current version; add its value with: printf '%s' \"\$VALUE\" | aws secretsmanager put-secret-value --secret-id $secret --region $AWS_REGION --secret-string file:///dev/stdin (see docs/deploy.md \"Secrets to add\")" >&2
  done
  exit 1
fi
