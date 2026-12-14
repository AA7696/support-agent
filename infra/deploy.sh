#!/usr/bin/env bash
# Roll the running environment over to the images tagged <tag> (Step 9.4, D-052). The CI
# workflow runs it after every push to master; it needs the AWS CLI and jq.
#
#   bash infra/deploy.sh 1a2b3c4
#
# 1. If no environment is up, there is nothing to do: the images wait in ECR.
# 2. Each app gets a new task definition revision: the current one with the new image.
# 3. Migrations run with the new image before any new code takes traffic. The old code is
#    still serving meanwhile, so a migration must only add (a column, a table); removing
#    something waits for a later release, once no running code uses it (D-052).
# 4. Each service rolls over: ECS starts the new tasks, waits for them to be healthy, then
#    stops the old ones. If the new ones never become healthy, the circuit breaker puts
#    the old revision back, and this script fails.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")"

if [ $# -ne 1 ] || ! [[ $1 =~ ^[0-9a-f]{7,40}$ ]]; then
  echo "usage: $0 <commit hash the images are tagged with>" >&2
  exit 2
fi
tag=$1
cluster=${CLUSTER:-support-agent}
services=(web api worker store-api)

# --- 1. Is an environment up? -------------------------------------------------------------
active=$(aws ecs describe-clusters --clusters "$cluster" \
  --query "length(clusters[?status=='ACTIVE'])" --output text)
if [ "$active" != "1" ]; then
  echo "No environment is up (no active cluster $cluster), so nothing to deploy."
  echo "The images for $tag are in ECR; \"Environment up\" will start from them."
  exit 0
fi

# --- 2. New task definition revisions -------------------------------------------------------
# Keep only the fields register-task-definition accepts; swap the tag at the end of each
# image name.
declare -A revision
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
for family in "${services[@]}" ops; do
  aws ecs describe-task-definition --task-definition "support-agent-$family" \
    --query taskDefinition --output json >"$work/current.json"
  # The new definition goes through a file: the AWS CLI didn't read it from a pipe
  # (file:///dev/stdin gave "Invalid JSON received" on GitHub's runners).
  jq --arg tag "$tag" '
    .containerDefinitions |= map(.image |= sub(":[^:/]+$"; ":" + $tag))
    | {family, taskRoleArn, executionRoleArn, networkMode, containerDefinitions,
       volumes, placementConstraints, requiresCompatibilities, cpu, memory,
       runtimePlatform}
    | with_entries(select(.value != null))' "$work/current.json" >"$work/new.json"
  jq -e '.family and (.containerDefinitions | length > 0)' "$work/new.json" >/dev/null || {
    echo "::error::Couldn't build the new task definition for $family"
    exit 1
  }
  revision[$family]=$(aws ecs register-task-definition --cli-input-json "file://$work/new.json" \
    --query taskDefinition.taskDefinitionArn --output text)
  echo "$family: ${revision[$family]##*/} ($(jq -r '.containerDefinitions[0].image | sub(".*/"; "")' "$work/new.json"))"
done

# --- 3. Migrations, with the new image --------------------------------------------------------
# run-task.sh runs the family's newest revision: the one just registered.
bash run-task.sh api alembic upgrade head

# --- 4. Roll the services over ------------------------------------------------------------------
for s in "${services[@]}"; do
  aws ecs update-service --cluster "$cluster" --service "$s" \
    --task-definition "${revision[$s]}" --query service.serviceName --output text >/dev/null
  echo "$s: rolling over to ${revision[$s]##*/}"
done

# Done when each service's primary deployment is the new revision and COMPLETED. If the
# circuit breaker rolled back, the primary deployment is the old revision again.
pending=("${services[@]}")
failed=()
deadline=$((SECONDS + 900))
while [ ${#pending[@]} -gt 0 ]; do
  if [ $SECONDS -gt $deadline ]; then
    echo "::error::Still rolling out after 15 minutes: ${pending[*]}"
    exit 1
  fi
  sleep 15
  still=()
  for s in "${pending[@]}"; do
    read -r running state < <(aws ecs describe-services --cluster "$cluster" --services "$s" \
      --query "services[0].deployments[?status=='PRIMARY'] | [0].[taskDefinition, rolloutState]" \
      --output text)
    if [ "$running" != "${revision[$s]}" ] || [ "$state" = "FAILED" ]; then
      echo "::error::$s: the new tasks never became healthy; ECS rolled back to the previous version. See the logs: aws logs tail /support-agent/$s"
      failed+=("$s")
    elif [ "$state" = "COMPLETED" ]; then
      echo "$s: deployed"
    else
      still+=("$s")
    fi
  done
  pending=("${still[@]+"${still[@]}"}")
done

if [ ${#failed[@]} -gt 0 ]; then
  exit 1
fi
echo "Deployed $tag."
