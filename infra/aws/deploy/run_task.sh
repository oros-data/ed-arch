#!/bin/sh
set -eu
: "${AWS_REGION:?set AWS_REGION to the region infra/aws was applied in}"
: "${ECS_CLUSTER:?set ECS_CLUSTER to the ecs_cluster_name output of infra/aws}"
: "${TASK_SUBNETS:?set TASK_SUBNETS to the comma-separated task_subnet_ids output of infra/aws}"
: "${TASK_SECURITY_GROUPS:?set TASK_SECURITY_GROUPS to the comma-separated security groups the task runs with, such as database_task_security_group_ids}"
: "${TASK_ASSIGN_PUBLIC_IP:?set TASK_ASSIGN_PUBLIC_IP to the task_assign_public_ip output of infra/aws (true or false)}"
if [ "$#" -lt 2 ]; then
  echo "usage: run_task.sh TASK_DEFINITION_ARN CONTAINER [COMMAND ...]" >&2
  exit 2
fi
task_definition=$1
container=$2
shift 2
timeout="${TASK_TIMEOUT_SECONDS:-900}"
case "$TASK_ASSIGN_PUBLIC_IP" in
  true) public_ip=ENABLED ;;
  false) public_ip=DISABLED ;;
  *)
    echo "run_task: TASK_ASSIGN_PUBLIC_IP must be true or false, got '$TASK_ASSIGN_PUBLIC_IP'" >&2
    exit 2
    ;;
esac
json_string() {
  printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')"
}
network="awsvpcConfiguration={subnets=[$TASK_SUBNETS],securityGroups=[$TASK_SECURITY_GROUPS],assignPublicIp=$public_ip}"
if [ "$#" -gt 0 ]; then
  command=""
  for word in "$@"; do
    command="${command:+$command,}$(json_string "$word")"
  done
  set -- --overrides "{\"containerOverrides\":[{\"name\":$(json_string "$container"),\"command\":[$command]}]}"
fi
started=$(aws ecs run-task --region "$AWS_REGION" --cluster "$ECS_CLUSTER" --task-definition "$task_definition" \
  --launch-type FARGATE --count 1 --started-by deploy --network-configuration "$network" "$@" \
  --query '[tasks[0].taskArn, failures[0].reason]' --output text)
task=${started%%	*}
if [ -z "$task" ] || [ "$task" = "None" ]; then
  echo "run_task: ECS started no task of $task_definition in $ECS_CLUSTER: ${started#*	}; check the subnets, security groups and that the deploy role may ecs:RunTask it" >&2
  exit 1
fi
echo "run_task: started $task ($task_definition), waiting up to ${timeout}s for it to stop" >&2
deadline=$(( $(date +%s) + timeout ))
while :; do
  state=$(aws ecs describe-tasks --region "$AWS_REGION" --cluster "$ECS_CLUSTER" --tasks "$task" \
    --query "tasks[0].[lastStatus, containers[?name=='$container'] | [0].exitCode, stoppedReason]" --output text)
  status=$(printf '%s' "$state" | cut -f1)
  if [ "$status" = "STOPPED" ]; then
    break
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "run_task: $task is still $status after ${timeout}s; it was left running, look at it in the ECS console or stop it with aws ecs stop-task --cluster $ECS_CLUSTER --task $task" >&2
    exit 1
  fi
  sleep 10
done
exit_code=$(printf '%s' "$state" | cut -f2)
reason=$(printf '%s' "$state" | cut -f3)
logs="the log stream $container/$container/${task##*/} of the task definition's log group"
if [ "$exit_code" = "0" ]; then
  echo "run_task: $task exited 0" >&2
  exit 0
fi
if [ "$exit_code" = "None" ] || [ -z "$exit_code" ]; then
  echo "run_task: $task stopped before $container ran: $reason; check that the image exists and that ed-arch-ecs-execution may pull it" >&2
  exit 1
fi
echo "run_task: $task exited $exit_code ($reason); read $logs" >&2
exit 1
