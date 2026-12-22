#!/bin/sh
set -eu
: "${AWS_REGION:?set AWS_REGION to the region infra/aws was applied in}"
: "${ECS_CLUSTER:?set ECS_CLUSTER to the ecs_cluster_name output of infra/aws}"
: "${PROCESSOR_SERVICE:?set PROCESSOR_SERVICE to the processor_service output of infra/aws/services}"
: "${PROCESSOR_TASK_DEFINITION_ARN:?set PROCESSOR_TASK_DEFINITION_ARN to the processor_task_definition_arn output of infra/aws/services}"
timeout="${ROLLOUT_TIMEOUT_SECONDS:-1200}"
deadline=$(( $(date +%s) + timeout ))
while :; do
  primary=$(aws ecs describe-services --region "$AWS_REGION" --cluster "$ECS_CLUSTER" --services "$PROCESSOR_SERVICE" \
    --query "services[0].deployments[?status=='PRIMARY'] | [0].[taskDefinition, rolloutState, rolloutStateReason]" --output text)
  task_definition=$(printf '%s' "$primary" | cut -f1)
  rollout=$(printf '%s' "$primary" | cut -f2)
  reason=$(printf '%s' "$primary" | cut -f3)
  if [ "$task_definition" != "$PROCESSOR_TASK_DEFINITION_ARN" ]; then
    echo "wait_processor: the service's primary deployment runs $task_definition, not $PROCESSOR_TASK_DEFINITION_ARN: the circuit breaker rolled the new tasks back ($reason); read the stopped tasks of $PROCESSOR_SERVICE and the /ecs/ed-arch-processor log group" >&2
    exit 1
  fi
  case "$rollout" in
    COMPLETED)
      echo "wait_processor: $PROCESSOR_SERVICE runs $task_definition" >&2
      exit 0
      ;;
    FAILED)
      echo "wait_processor: the rollout of $task_definition failed ($reason); read the stopped tasks of $PROCESSOR_SERVICE and the /ecs/ed-arch-processor log group" >&2
      exit 1
      ;;
  esac
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "wait_processor: $PROCESSOR_SERVICE is still $rollout after ${timeout}s; read its events in the ECS console" >&2
    exit 1
  fi
  sleep 15
done
