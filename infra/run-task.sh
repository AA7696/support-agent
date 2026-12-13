#!/usr/bin/env bash
# Run a one-off command in a fresh Fargate task, wait for it and show its output
# (Step 9.3b, D-051). Same image, settings and secrets as the service; only the command
# changes.
#
#   export AWS_PROFILE=support-agent
#   bash infra/run-task.sh api alembic upgrade head
#   bash infra/run-task.sh store-api store-reset
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash: leave /support-agent/... alone
cd "$(dirname "$0")/app"

if [ $# -lt 2 ]; then
  echo "usage: $0 <web|api|worker|store-api> <command...>" >&2
  exit 2
fi
app=$1
shift

cluster=$(terraform output -raw cluster_name)
subnets=$(terraform output -json public_subnet_ids | tr -d '[]" \n\r')
sg=$(terraform output -raw app_security_group_id)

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
