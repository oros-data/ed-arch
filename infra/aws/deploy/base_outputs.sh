#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
lines=""
read_output() {
  if ! value=$(tofu -chdir=infra/aws output "$1" "$2"); then
    echo "base_outputs: could not read the output $2 of infra/aws, see the tofu error above; infra/aws must be initialized with its state bucket and applied (see docs/deploy.md \"Deploying by hand (AWS)\")" >&2
    exit 1
  fi
}
add() {
  lines="$lines$1=$2
"
}
for pair in \
  REGISTRY=ecr_registry_prefix \
  ECS_CLUSTER=ecs_cluster_name \
  REQUIRED_SECRET_ARNS=required_secret_arns \
  SMOKE_TOKEN_SECRET_NAME=smoke_token_secret_name \
  DYNAMODB_TABLE=dynamodb_table \
  SNS_TOPIC_ARN=sns_topic_arn
do
  read_output -raw "${pair#*=}"
  add "${pair%%=*}" "$value"
done
read_output -json task_subnet_ids
add TASK_SUBNETS "$(printf '%s' "$value" | tr -d '[]" \n')"
read_output -json database_task_security_group_ids
add DATABASE_TASK_SECURITY_GROUPS "$(printf '%s' "$value" | tr -d '[]" \n')"
read_output -json task_assign_public_ip
add TASK_ASSIGN_PUBLIC_IP "$value"
printf '%s' "$lines"
