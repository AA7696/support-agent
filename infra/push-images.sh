#!/usr/bin/env bash
# Build the three images at the current commit and push them to ECR (Step 9.3a, D-050).
#
#   export AWS_PROFILE=support-agent
#   infra/push-images.sh
#
# The tag is the commit's short hash, and ECR tags can't be overwritten (D-048), so an
# image always matches the code it was built from. That's why the apps' folders must
# have no uncommitted changes.
set -euo pipefail
cd "$(dirname "$0")/.."

if ! git diff --quiet HEAD -- backend store_api web; then
  echo "backend/, store_api/ or web/ has uncommitted changes: commit first (the tag is the commit)." >&2
  exit 1
fi

TAG=$(git rev-parse --short=7 HEAD) # the workflows compute it the same way
REGION=${AWS_REGION:-ap-southeast-2}
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"

# name in ECR : folder
for pair in backend:backend store-api:store_api web:web; do
  name=${pair%%:*}
  dir=${pair#*:}
  image="$REGISTRY/support-agent/$name:$TAG"
  echo "== $image"
  # Tags can't be overwritten, so an image that's already there is already right
  # (a re-run of the workflow, or a push from the laptop first).
  if aws ecr describe-images --region "$REGION" --repository-name "support-agent/$name" \
    --image-ids imageTag="$TAG" >/dev/null 2>&1; then
    echo "already in ECR: skipped"
    continue
  fi
  docker build --platform linux/amd64 -t "$image" "$dir"
  docker push "$image"
done

echo
echo "Pushed tag $TAG. Give it to terraform in infra/app: -var image_tag=$TAG"
