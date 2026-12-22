#!/bin/sh
set -eu

usage() {
  echo "usage: $0 --account AWS_ACCOUNT_ID --region AWS_REGION --repository OWNER/REPOSITORY [--branch DEPLOY_BRANCH]" >&2
  echo "   or: AWS_ACCOUNT_ID=... AWS_REGION=... GITHUB_REPOSITORY=... [DEPLOY_BRANCH=dev] $0" >&2
  echo "optional names the policies cover, each equal to the infra/aws variable of the same meaning (defaults are the variable defaults):" >&2
  echo "   --sns-topic SNS_TOPIC --sqs-queue SQS_QUEUE --sqs-dead-letter-queue SQS_DEAD_LETTER_QUEUE --dynamodb-table DYNAMODB_TABLE" >&2
  echo "   --sender-token-prefix SENDER_TOKEN_SECRET_PREFIX --encryption-keyring-secret IDENTIFIER_ENCRYPTION_KEYRING_SECRET" >&2
  echo "   --blind-index-keyring-secret IDENTIFIER_BLIND_INDEX_KEYRING_SECRET --smoke-token-secret SMOKE_TOKEN_SECRET" >&2
  echo "   --ecr-repository-prefix ECR_REPOSITORY_PREFIX --rds-identifier RDS_IDENTIFIER" >&2
  echo "   --processor-database-user PROCESSOR_DATABASE_USER --migrator-database-user MIGRATOR_DATABASE_USER" >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --account|--region|--repository|--branch|--sns-topic|--sqs-queue|--sqs-dead-letter-queue|--dynamodb-table|--sender-token-prefix|--encryption-keyring-secret|--blind-index-keyring-secret|--smoke-token-secret|--ecr-repository-prefix|--rds-identifier|--processor-database-user|--migrator-database-user)
      if [ "$#" -lt 2 ]; then
        echo "bootstrap: $1 needs a value" >&2
        usage
        exit 2
      fi
      case "$1" in
        --account) AWS_ACCOUNT_ID="$2" ;;
        --region) AWS_REGION="$2" ;;
        --repository) GITHUB_REPOSITORY="$2" ;;
        --branch) DEPLOY_BRANCH="$2" ;;
        --sns-topic) SNS_TOPIC="$2" ;;
        --sqs-queue) SQS_QUEUE="$2" ;;
        --sqs-dead-letter-queue) SQS_DEAD_LETTER_QUEUE="$2" ;;
        --dynamodb-table) DYNAMODB_TABLE="$2" ;;
        --sender-token-prefix) SENDER_TOKEN_SECRET_PREFIX="$2" ;;
        --encryption-keyring-secret) IDENTIFIER_ENCRYPTION_KEYRING_SECRET="$2" ;;
        --blind-index-keyring-secret) IDENTIFIER_BLIND_INDEX_KEYRING_SECRET="$2" ;;
        --smoke-token-secret) SMOKE_TOKEN_SECRET="$2" ;;
        --ecr-repository-prefix) ECR_REPOSITORY_PREFIX="$2" ;;
        --rds-identifier) RDS_IDENTIFIER="$2" ;;
        --processor-database-user) PROCESSOR_DATABASE_USER="$2" ;;
        --migrator-database-user) MIGRATOR_DATABASE_USER="$2" ;;
      esac
      shift 2
      ;;
    *) echo "bootstrap: unknown argument $1" >&2; usage; exit 2 ;;
  esac
done

failed=0
require() {
  if [ -z "$2" ]; then
    echo "bootstrap: $1 is not set; $3" >&2
    failed=1
  fi
}
check() {
  if [ -n "$2" ] && ! printf '%s' "$2" | grep -Eq "$3"; then
    echo "bootstrap: $1=$2 is not valid; $4" >&2
    failed=1
  fi
}
DEPLOY_BRANCH="${DEPLOY_BRANCH:-dev}"
SNS_TOPIC="${SNS_TOPIC:-events}"
SQS_QUEUE="${SQS_QUEUE:-processer}"
SQS_DEAD_LETTER_QUEUE="${SQS_DEAD_LETTER_QUEUE:-processer-dead-letter}"
DYNAMODB_TABLE="${DYNAMODB_TABLE:-receipts}"
SENDER_TOKEN_SECRET_PREFIX="${SENDER_TOKEN_SECRET_PREFIX:-webhook-token--}"
IDENTIFIER_ENCRYPTION_KEYRING_SECRET="${IDENTIFIER_ENCRYPTION_KEYRING_SECRET:-identifier_encryption_keyring}"
IDENTIFIER_BLIND_INDEX_KEYRING_SECRET="${IDENTIFIER_BLIND_INDEX_KEYRING_SECRET:-identifier_blind_index_keyring}"
SMOKE_TOKEN_SECRET="${SMOKE_TOKEN_SECRET:-webhook-token--smoke--pixel}"
ECR_REPOSITORY_PREFIX="${ECR_REPOSITORY_PREFIX:-ed-arch}"
RDS_IDENTIFIER="${RDS_IDENTIFIER:-ed-arch}"
PROCESSOR_DATABASE_USER="${PROCESSOR_DATABASE_USER:-edarch_processor}"
MIGRATOR_DATABASE_USER="${MIGRATOR_DATABASE_USER:-edarch_migrator}"
require AWS_ACCOUNT_ID "${AWS_ACCOUNT_ID:-}" "set it to the 12-digit id of the AWS account to deploy to (--account)"
require AWS_REGION "${AWS_REGION:-}" "set it to the AWS region to deploy to, chosen by you (--region)"
require GITHUB_REPOSITORY "${GITHUB_REPOSITORY:-}" "set it to the OWNER/REPOSITORY whose workflows may deploy (--repository)"
check AWS_ACCOUNT_ID "${AWS_ACCOUNT_ID:-}" '^[0-9]{12}$' "an AWS account id is exactly 12 digits"
check AWS_REGION "${AWS_REGION:-}" '^[a-z]{2}(-[a-z]+)+-[0-9]$' "give an AWS region code"
check GITHUB_REPOSITORY "${GITHUB_REPOSITORY:-}" '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$' "give OWNER/REPOSITORY as GitHub shows it, with the same letter case"
check DEPLOY_BRANCH "$DEPLOY_BRANCH" '^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$' "give a branch name of letters, digits, '.', '_', '-' and '/'"
check SNS_TOPIC "$SNS_TOPIC" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
check SQS_QUEUE "$SQS_QUEUE" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
check SQS_DEAD_LETTER_QUEUE "$SQS_DEAD_LETTER_QUEUE" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
check DYNAMODB_TABLE "$DYNAMODB_TABLE" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
check SENDER_TOKEN_SECRET_PREFIX "$SENDER_TOKEN_SECRET_PREFIX" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
check IDENTIFIER_ENCRYPTION_KEYRING_SECRET "$IDENTIFIER_ENCRYPTION_KEYRING_SECRET" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
check IDENTIFIER_BLIND_INDEX_KEYRING_SECRET "$IDENTIFIER_BLIND_INDEX_KEYRING_SECRET" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
check SMOKE_TOKEN_SECRET "$SMOKE_TOKEN_SECRET" '^[A-Za-z0-9_.-]+$' "use letters, digits, '.', '_' and '-' only"
case "$SMOKE_TOKEN_SECRET" in
  "$SENDER_TOKEN_SECRET_PREFIX"*) ;;
  *)
    echo "bootstrap: SMOKE_TOKEN_SECRET=$SMOKE_TOKEN_SECRET is not valid; it must start with SENDER_TOKEN_SECRET_PREFIX=$SENDER_TOKEN_SECRET_PREFIX, as smoke_token_secret_name of infra/aws" >&2
    failed=1
    ;;
esac
check ECR_REPOSITORY_PREFIX "$ECR_REPOSITORY_PREFIX" '^[a-z0-9]+([._-][a-z0-9]+)*(/[a-z0-9]+([._-][a-z0-9]+)*)*$' "give an ECR repository name prefix of lower case letters, digits, '.', '_', '-' and '/'"
check RDS_IDENTIFIER "$RDS_IDENTIFIER" '^[a-z]([a-z0-9]|-[a-z0-9])*$' "give an RDS instance identifier: lower case letters, digits and single hyphens, starting with a letter"
check PROCESSOR_DATABASE_USER "$PROCESSOR_DATABASE_USER" '^[a-z_][a-z0-9_]*$' "give a lower case Postgres user name of letters, digits and '_'"
check MIGRATOR_DATABASE_USER "$MIGRATOR_DATABASE_USER" '^[a-z_][a-z0-9_]*$' "give a lower case Postgres user name of letters, digits and '_'"
if [ "$failed" -ne 0 ]; then
  usage
  exit 2
fi
if ! command -v aws >/dev/null 2>&1; then
  echo "bootstrap: the aws CLI (version 2) is not on the PATH; install it and sign in to account $AWS_ACCOUNT_ID" >&2
  exit 1
fi

export AWS_REGION
export AWS_PAGER=""
NAME_PREFIX="ed-arch"
DEPLOY_ROLE="$NAME_PREFIX-deploy"
PLAN_ROLE="$NAME_PREFIX-plan"
BOUNDARY_POLICY="$NAME_PREFIX-workload-boundary"
DEPLOY_MANAGED_POLICIES="data compute network"
STATE_BUCKET="$NAME_PREFIX-tfstate-$AWS_ACCOUNT_ID-$AWS_REGION"
OIDC_HOST="token.actions.githubusercontent.com"
OIDC_AUDIENCE="sts.amazonaws.com"
OIDC_PROVIDER_ARN="arn:aws:iam::$AWS_ACCOUNT_ID:oidc-provider/$OIDC_HOST"
DEPLOY_ROLE_ARN="arn:aws:iam::$AWS_ACCOUNT_ID:role/$DEPLOY_ROLE"
PLAN_ROLE_ARN="arn:aws:iam::$AWS_ACCOUNT_ID:role/$PLAN_ROLE"
TEMPLATES="$(dirname "$0")/bootstrap"

if [ -z "${GITHUB_REPOSITORY_ID:-}" ] || [ -z "${GITHUB_REPOSITORY_OWNER_ID:-}" ]; then
  if ! command -v gh >/dev/null 2>&1; then
    echo "bootstrap: GITHUB_REPOSITORY_ID and GITHUB_REPOSITORY_OWNER_ID are not both set and the gh CLI is not on the PATH to look them up; install gh and sign in (gh auth login), or set both to the output of: gh api repos/$GITHUB_REPOSITORY --jq '.id, .owner.id'" >&2
    exit 2
  fi
  echo "bootstrap: looking up the repository id and owner id of $GITHUB_REPOSITORY with gh api"
  if ! repository_lookup=$(gh api "repos/$GITHUB_REPOSITORY" --jq '.full_name, .id, .owner.id'); then
    echo "bootstrap: gh api repos/$GITHUB_REPOSITORY failed; check that gh is signed in (gh auth status) to an account that can read the repository, or set GITHUB_REPOSITORY_ID and GITHUB_REPOSITORY_OWNER_ID" >&2
    exit 1
  fi
  repository_full_name=$(printf '%s\n' "$repository_lookup" | sed -n 1p)
  if [ "$repository_full_name" != "$GITHUB_REPOSITORY" ]; then
    echo "bootstrap: GitHub names the repository $repository_full_name, not GITHUB_REPOSITORY=$GITHUB_REPOSITORY; give it with the same letter case, since the token claims are compared exactly" >&2
    exit 2
  fi
  GITHUB_REPOSITORY_ID="${GITHUB_REPOSITORY_ID:-$(printf '%s\n' "$repository_lookup" | sed -n 2p)}"
  GITHUB_REPOSITORY_OWNER_ID="${GITHUB_REPOSITORY_OWNER_ID:-$(printf '%s\n' "$repository_lookup" | sed -n 3p)}"
fi
for numeric_id in "GITHUB_REPOSITORY_ID=$GITHUB_REPOSITORY_ID" "GITHUB_REPOSITORY_OWNER_ID=$GITHUB_REPOSITORY_OWNER_ID"; do
  if ! printf '%s' "${numeric_id#*=}" | grep -Eq '^[1-9][0-9]*$'; then
    echo "bootstrap: $numeric_id is not valid; give the numeric id GitHub shows: gh api repos/$GITHUB_REPOSITORY --jq '.id, .owner.id'" >&2
    exit 2
  fi
done
GITHUB_REPOSITORY_IMMUTABLE="${GITHUB_REPOSITORY%%/*}@$GITHUB_REPOSITORY_OWNER_ID/${GITHUB_REPOSITORY#*/}@$GITHUB_REPOSITORY_ID"
echo "bootstrap: the roles trust both GitHub subject formats of the repository: repo:$GITHUB_REPOSITORY:... and the immutable repo:$GITHUB_REPOSITORY_IMMUTABLE:..."

echo "bootstrap: checking that the credentials in use belong to account $AWS_ACCOUNT_ID"
caller_account=$(aws sts get-caller-identity --query Account --output text)
caller_arn=$(aws sts get-caller-identity --query Arn --output text)
if [ "$caller_account" != "$AWS_ACCOUNT_ID" ]; then
  echo "bootstrap: the credentials in use ($caller_arn) belong to account $caller_account, not AWS_ACCOUNT_ID=$AWS_ACCOUNT_ID; sign in to account $AWS_ACCOUNT_ID (for example AWS_PROFILE=<profile> after aws sso login) and run again" >&2
  exit 1
fi
case "$caller_arn" in
  arn:aws:*) ;;
  *)
    echo "bootstrap: the credentials in use ($caller_arn) are not in the standard aws partition; infra/aws and these policies only write arn:aws: ARNs" >&2
    exit 1
    ;;
esac

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
render() {
  sed \
    -e "s|@ACCOUNT_ID@|$AWS_ACCOUNT_ID|g" \
    -e "s|@REGION@|$AWS_REGION|g" \
    -e "s|@GITHUB_REPOSITORY@|$GITHUB_REPOSITORY|g" \
    -e "s|@GITHUB_REPOSITORY_IMMUTABLE@|$GITHUB_REPOSITORY_IMMUTABLE|g" \
    -e "s|@DEPLOY_BRANCH@|$DEPLOY_BRANCH|g" \
    -e "s|@STATE_BUCKET@|$STATE_BUCKET|g" \
    -e "s|@NAME_PREFIX@|$NAME_PREFIX|g" \
    -e "s|@DEPLOY_ROLE@|$DEPLOY_ROLE|g" \
    -e "s|@PLAN_ROLE@|$PLAN_ROLE|g" \
    -e "s|@SNS_TOPIC@|$SNS_TOPIC|g" \
    -e "s|@SQS_QUEUE@|$SQS_QUEUE|g" \
    -e "s|@SQS_DEAD_LETTER_QUEUE@|$SQS_DEAD_LETTER_QUEUE|g" \
    -e "s|@DYNAMODB_TABLE@|$DYNAMODB_TABLE|g" \
    -e "s|@SENDER_TOKEN_SECRET_PREFIX@|$SENDER_TOKEN_SECRET_PREFIX|g" \
    -e "s|@ENCRYPTION_KEYRING_SECRET@|$IDENTIFIER_ENCRYPTION_KEYRING_SECRET|g" \
    -e "s|@BLIND_INDEX_KEYRING_SECRET@|$IDENTIFIER_BLIND_INDEX_KEYRING_SECRET|g" \
    -e "s|@SMOKE_TOKEN_SECRET@|$SMOKE_TOKEN_SECRET|g" \
    -e "s|@ECR_REPOSITORY_PREFIX@|$ECR_REPOSITORY_PREFIX|g" \
    -e "s|@RDS_IDENTIFIER@|$RDS_IDENTIFIER|g" \
    -e "s|@PROCESSOR_DATABASE_USER@|$PROCESSOR_DATABASE_USER|g" \
    -e "s|@MIGRATOR_DATABASE_USER@|$MIGRATOR_DATABASE_USER|g" \
    -e "s|@BOUNDARY_POLICY@|$BOUNDARY_POLICY|g" \
    "$TEMPLATES/$1" > "$WORK/$1"
}
for template in state-bucket-policy.json deploy-trust.json deploy-policy.json deploy-data-policy.json deploy-compute-policy.json deploy-network-policy.json plan-trust.json plan-policy.json workload-boundary.json; do
  render "$template"
done

within_limit() {
  size=$(tr -d ' \t\r\n' < "$WORK/$1" | wc -c | tr -d ' ')
  if [ "$size" -gt "$2" ]; then
    echo "bootstrap: $1 renders to $size characters without whitespace, over the IAM limit of $2 for $3; shorten the names given to the bootstrap" >&2
    exit 2
  fi
}
within_limit deploy-policy.json 10240 "the inline policies of a role"
within_limit plan-policy.json 10240 "the inline policies of a role"
for template in workload-boundary.json deploy-data-policy.json deploy-compute-policy.json deploy-network-policy.json; do
  within_limit "$template" 6144 "a managed policy"
done

echo "bootstrap: state bucket s3://$STATE_BUCKET"
if aws s3api head-bucket --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" >/dev/null 2>&1; then
  bucket_region=$(aws s3api head-bucket --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" --query BucketRegion --output text)
  if [ "$bucket_region" != "$AWS_REGION" ]; then
    echo "bootstrap: s3://$STATE_BUCKET exists in region $bucket_region, not $AWS_REGION; the OpenTofu backend must name the bucket's own region (an aws CLI too old to report BucketRegion prints None: update it)" >&2
    exit 1
  fi
elif ! aws s3 mb "s3://$STATE_BUCKET" --region "$AWS_REGION"; then
  echo "bootstrap: could not create s3://$STATE_BUCKET; bucket names are global, so check that no other account owns it and that these credentials may run s3:CreateBucket" >&2
  exit 1
fi
aws s3api put-public-access-block --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-ownership-controls --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
  --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
aws s3api put-bucket-versioning --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
  --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-policy --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
  --policy "file://$WORK/state-bucket-policy.json"
aws s3api put-bucket-tagging --bucket "$STATE_BUCKET" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
  --tagging "TagSet=[{Key=application,Value=$NAME_PREFIX},{Key=managed-by,Value=bootstrap}]"

echo "bootstrap: GitHub OIDC identity provider $OIDC_HOST with audience $OIDC_AUDIENCE"
if aws iam get-open-id-connect-provider --open-id-connect-provider-arn "$OIDC_PROVIDER_ARN" >/dev/null 2>&1; then
  aws iam add-client-id-to-open-id-connect-provider \
    --open-id-connect-provider-arn "$OIDC_PROVIDER_ARN" \
    --client-id "$OIDC_AUDIENCE"
else
  aws iam create-open-id-connect-provider \
    --url "https://$OIDC_HOST" \
    --client-id-list "$OIDC_AUDIENCE" \
    --tags "Key=application,Value=$NAME_PREFIX" "Key=managed-by,Value=bootstrap" >/dev/null
fi

echo "bootstrap: permissions boundary policy $BOUNDARY_POLICY for the roles infra/aws creates; the policies cover topic $SNS_TOPIC, queues $SQS_QUEUE and $SQS_DEAD_LETTER_QUEUE, table $DYNAMODB_TABLE, secrets $SENDER_TOKEN_SECRET_PREFIX*, $IDENTIFIER_ENCRYPTION_KEYRING_SECRET, $IDENTIFIER_BLIND_INDEX_KEYRING_SECRET and $SMOKE_TOKEN_SECRET, repositories $ECR_REPOSITORY_PREFIX/*, Postgres instance $RDS_IDENTIFIER and database users $PROCESSOR_DATABASE_USER and $MIGRATOR_DATABASE_USER"
echo "bootstrap: if you change one of these names in infra/aws, run this bootstrap again with the same value"
ensure_policy() {
  policy_name="$1"
  document="$2"
  description="$3"
  policy_arn="arn:aws:iam::$AWS_ACCOUNT_ID:policy/$policy_name"
  if aws iam get-policy --policy-arn "$policy_arn" >/dev/null 2>&1; then
    version_count=$(aws iam list-policy-versions --policy-arn "$policy_arn" --query 'length(Versions)' --output text)
    if [ "$version_count" -ge 5 ]; then
      oldest_version=$(aws iam list-policy-versions --policy-arn "$policy_arn" \
        --query 'sort_by(Versions[?!IsDefaultVersion],&CreateDate)[0].VersionId' --output text)
      aws iam delete-policy-version --policy-arn "$policy_arn" --version-id "$oldest_version"
    fi
    aws iam create-policy-version --policy-arn "$policy_arn" \
      --policy-document "file://$WORK/$document" --set-as-default >/dev/null
  else
    aws iam create-policy --policy-name "$policy_name" \
      --policy-document "file://$WORK/$document" \
      --description "$description" \
      --tags "Key=application,Value=$NAME_PREFIX" "Key=managed-by,Value=bootstrap" >/dev/null
  fi
}
ensure_policy "$BOUNDARY_POLICY" workload-boundary.json "Caps what every $NAME_PREFIX-* role created by infra/aws can ever do."

ensure_role() {
  role="$1"
  trust="$2"
  policy="$3"
  description="$4"
  if aws iam get-role --role-name "$role" >/dev/null 2>&1; then
    aws iam update-assume-role-policy --role-name "$role" --policy-document "file://$WORK/$trust"
    aws iam update-role --role-name "$role" --description "$description"
  else
    aws iam create-role --role-name "$role" \
      --assume-role-policy-document "file://$WORK/$trust" \
      --description "$description" \
      --tags "Key=application,Value=$NAME_PREFIX" "Key=managed-by,Value=bootstrap" >/dev/null
  fi
  aws iam put-role-policy --role-name "$role" --policy-name "$role" --policy-document "file://$WORK/$policy"
}

warn_unexpected_policies() {
  role="$1"
  expected="$2"
  unexpected=""
  for policy_arn in $(aws iam list-attached-role-policies --role-name "$role" --query 'AttachedPolicies[].PolicyArn' --output text); do
    case " $expected None " in
      *" $policy_arn "*) ;;
      *) unexpected="${unexpected:+$unexpected }$policy_arn" ;;
    esac
  done
  if [ -n "$unexpected" ]; then
    echo "bootstrap: warning: $role also has these managed policies attached, which this script neither grants nor removes: $unexpected" >&2
  fi
}

echo "bootstrap: role $DEPLOY_ROLE for a manual run on $DEPLOY_BRANCH or a pushed v* tag of $GITHUB_REPOSITORY"
ensure_role "$DEPLOY_ROLE" deploy-trust.json deploy-policy.json \
  "Runs the GitHub deploy-aws workflow of $GITHUB_REPOSITORY: applies infra/aws."
deploy_policy_arns=""
for part in $DEPLOY_MANAGED_POLICIES; do
  ensure_policy "$DEPLOY_ROLE-$part" "deploy-$part-policy.json" \
    "Part of what $DEPLOY_ROLE may do to apply infra/aws ($part); more than one managed policy only because IAM limits each to 6144 characters."
  aws iam attach-role-policy --role-name "$DEPLOY_ROLE" --policy-arn "arn:aws:iam::$AWS_ACCOUNT_ID:policy/$DEPLOY_ROLE-$part"
  deploy_policy_arns="${deploy_policy_arns:+$deploy_policy_arns }arn:aws:iam::$AWS_ACCOUNT_ID:policy/$DEPLOY_ROLE-$part"
done
warn_unexpected_policies "$DEPLOY_ROLE" "$deploy_policy_arns"

echo "bootstrap: role $PLAN_ROLE for pull requests of $GITHUB_REPOSITORY"
ensure_role "$PLAN_ROLE" plan-trust.json plan-policy.json \
  "Runs tofu plan of infra/aws on pull requests of $GITHUB_REPOSITORY: reads the state and the resources, changes nothing."
warn_unexpected_policies "$PLAN_ROLE" ""

echo
echo "bootstrap: done. Create these GitHub repository variables (Settings > Secrets and variables > Actions > Variables):"
echo "gh variable set AWS_ACCOUNT_ID --repo $GITHUB_REPOSITORY --body $AWS_ACCOUNT_ID"
echo "gh variable set AWS_REGION --repo $GITHUB_REPOSITORY --body $AWS_REGION"
echo "gh variable set AWS_DEPLOY_ROLE_ARN --repo $GITHUB_REPOSITORY --body $DEPLOY_ROLE_ARN"
echo "gh variable set AWS_PLAN_ROLE_ARN --repo $GITHUB_REPOSITORY --body $PLAN_ROLE_ARN"
echo "gh variable set AWS_STATE_BUCKET --repo $GITHUB_REPOSITORY --body $STATE_BUCKET"
