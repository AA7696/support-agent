#!/usr/bin/env bash
# Run a one-off command in a fresh Fargate task, wait for it and show its output
# (Step 9.3b, D-051). Same image, settings and secrets as the service; only the command
# changes.
#
#   export AWS_PROFILE=support-agent
#   bash infra/run-task.sh api alembic upgrade head
#   bash infra/run-task.sh store-api store-reset
#   bash infra/run-task.sh ops support-create-user ... --password-env STAFF_PASSWORD
#
# It needs no Terraform state: the network comes from the running worker service, so the
# deploy workflow (Step 9.4), which can't read the state, uses it too.
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash: leave /support-agent/... alone

if [ $# -lt 2 ]; then
  echo "usage: $0 <web|api|worker|store-api|ops> <command...>" >&2
  exit 2
fi
app=$1
shift

cluster=${CLUSTER:-support-agent}
# The worker's network: the public subnets and only the app security group, the one RDS
# and Valkey let in. A one-off task listens on nothing, so it needs no other group.
read -r subnets sg < <(aws ecs describe-services --cluster "$cluster" --services worker \
  --query "services[0].networkConfiguration.awsvpcConfiguration.[join(',', subnets), securityGroups[0]]" \
  --output text | tr -d '\r')

# ["alembic","upgrade","head"]
command=$(printf '"%s",' "$@")
overrides="{\"containerOverrides\":[{\"name\":\"$app\",\"command\":[${command%,}]}]}"

task=$(aws ecs run-task \
  --cluster "$cluster" \
  --task-definition "support-agent-$app" \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$subnets],securityGroups=[$sg],assignPublicIp=ENABLED}" \
  --overrides "$overrides" \
  --query "tasks[0].taskArn" --output text)
echo "Started ${task##*/}: $*"

aws ecs wait tasks-stopped --cluster "$cluster" --tasks "$task"
code=$(aws ecs describe-tasks --cluster "$cluster" --tasks "$task" \
  --query "tasks[0].containers[0].exitCode" --output text)

echo "--- output"
aws logs get-log-events \
  --log-group-name "/support-agent/$app" \
  --log-stream-name "ecs/$app/${task##*/}" \
  --query "events[].message" --output text | tr '\t' '\n'
echo "--- exit code: $code"
[ "$code" = "0" ]
