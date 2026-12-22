#!/usr/bin/env bash
# Deploy the API and the workers to one environment: `ENV=staging infra/scripts/deploy.sh` (ADR-030, ADR-038, ADR-040).
# Build once, deploy twice: staging builds the image and pushes it to ECR; production never builds, it runs the image
# staging already ran for the same code. Then: copy each service's latest task definition with that image, run the
# migrations as a one-off task, and roll the workers and the API.
# Terraform (`infra/terraform/tf.sh apply`) must have been applied and the secrets set (`set-secrets.sh`) first.
# STAGING_ANY_COMMIT=1 lets staging run a commit that isn't on `dev` yet (to try a branch); production has no such
# escape hatch.
set -euo pipefail
source "$(dirname "$0")/config.sh"
source "$(dirname "$0")/deploy-count.sh"
cd "$(git rev-parse --show-toplevel)"

step "1/7 Check the commit"
# An image must match a commit exactly, or no one can tell later what is running.
[[ -z "$(git status --porcelain)" ]] || die "uncommitted changes would be deployed untraceably; commit or remove them first"
git fetch --quiet origin "$RELEASE_BRANCH" ||
  die "couldn't fetch origin/$RELEASE_BRANCH. If it doesn't exist yet, create it (infra/README.md, \"Things only the owner can do\")"
COMMIT="$(git rev-parse HEAD)"
SHORT="${COMMIT:0:7}"
# The commit must be merged into this environment's branch: staging runs `dev`, production runs `main`.
if ! git merge-base --is-ancestor HEAD "origin/$RELEASE_BRANCH"; then
  if [[ "$ENV" == staging && "${STAGING_ANY_COMMIT:-}" == 1 ]]; then
    echo "warning: $SHORT isn't on origin/dev; deploying it to staging anyway (STAGING_ANY_COMMIT=1)"
  elif [[ "$ENV" == staging ]]; then
    die "$SHORT isn't on origin/dev: staging runs what's merged into dev. Merge it first, or set STAGING_ANY_COMMIT=1 to try it on staging on purpose"
  else
    die "$SHORT isn't on origin/main: production only runs what's merged into main. Run: git switch main && git pull"
  fi
fi
# The image is named after the API's code (the `apps/api` folder's git tree), not the commit: a release PR's merge
# commit into `main` is a new commit with the same code, so it still finds the image staging built and ran.
CODE="$(git rev-parse HEAD:apps/api)"
echo "commit $SHORT, API code $CODE"

# Prints the digest of the image tagged $1, or nothing if there is none. Any other error stops the deploy, so a
# broken AWS login is never mistaken for "not built yet".
image_digest() {
  local out
  if out="$(aws ecr describe-images --repository-name "$REPO" --image-ids imageTag="$1" \
    --query 'imageDetails[0].imageDigest' --output text 2>&1)"; then
    echo "$out"
  elif [[ "$out" == *ImageNotFoundException* ]]; then
    return 0
  else
    die "couldn't look up $REPO:$1: $out"
  fi
}

# Add tag $2 to the image with digest $1, without pulling or pushing it. Tags are immutable (bootstrap.sh), so a tag
# that is already there is checked, never moved.
add_tag() {
  local digest="$1" tag="$2" existing manifest media_type
  existing="$(image_digest "$tag")"
  if [[ -n "$existing" ]]; then
    [[ "$existing" == "$digest" ]] || die "$REPO:$tag already names another image ($existing), not $digest"
    return 0
  fi
  media_type="$(aws ecr batch-get-image --repository-name "$REPO" --image-ids imageDigest="$digest" \
    --query 'images[0].imageManifestMediaType' --output text)"
  manifest="$(aws ecr batch-get-image --repository-name "$REPO" --image-ids imageDigest="$digest" \
    --query 'images[0].imageManifest' --output text)"
  # --image-digest makes ECR refuse a manifest that isn't byte for byte the one it already has.
  aws ecr put-image --repository-name "$REPO" --image-tag "$tag" --image-digest "$digest" \
    --image-manifest "$manifest" --image-manifest-media-type "$media_type" >/dev/null
  echo "tagged: $REPO:$tag"
}

if [[ "$ENV" == staging ]]; then
  step "2/7 Build and push the image"
  DIGEST="$(image_digest "build-$CODE")"
  if [[ -n "$DIGEST" ]]; then
    echo "already built: $REPO:build-$CODE (the same API code was built before; reusing it)"
  else
    BUILT="$ECR_URI:build-$CODE"
    # ARM64 to match the task definition's runtimePlatform (ecs.tf).
    docker build --platform linux/arm64 --label "org.opencontainers.image.revision=$COMMIT" -t "$BUILT" apps/api
    aws ecr get-login-password | docker login --username AWS --password-stdin "${ECR_URI%%/*}" >/dev/null
    # Another deploy of the same code may have pushed it a moment ago; immutable tags refuse ours, theirs is used.
    docker push "$BUILT" || echo "push refused; checking whether the same code was pushed meanwhile"
    DIGEST="$(image_digest "build-$CODE")"
    [[ -n "$DIGEST" ]] || die "the push failed and ECR has no $REPO:build-$CODE"
  fi
else
  step "2/7 Find the image staging ran (production never builds)"
  # `staged-` is added only after staging deployed this code and ECS reported it healthy (step 7).
  DIGEST="$(image_digest "staged-$CODE")"
  [[ -n "$DIGEST" ]] ||
    die "this code ($SHORT) never ran on staging. Deploy it to staging first (ENV=staging infra/scripts/deploy.sh on dev), check it there, then release it to main"
  # A production tag keeps the image from ECR's cleanup while production may still start tasks from it.
  add_tag "$DIGEST" "prod-$CODE"
fi
# Tasks run the image by digest: exactly these bytes, whatever happens to tags later.
IMAGE="$ECR_URI@$DIGEST"
echo "image: $IMAGE"

step "3/7 Register task definitions with the image"
# Copy a family's latest revision with the new image; prints the new revision's ARN.
# The latest revision holds the newest settings: Terraform's after a change in ecs.tf or workers.tf, else the last
# deploy's. The read-only fields AWS adds are dropped, so it can be registered again.
register() {
  local task_def
  task_def="$(aws ecs describe-task-definition --task-definition "$1" --query taskDefinition --output json |
    jq --arg image "$IMAGE" '.containerDefinitions[0].image = $image
      | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities,
            .registeredAt, .registeredBy, .deregisteredAt)')"
  aws ecs register-task-definition --cli-input-json "$task_def" --query taskDefinition.taskDefinitionArn --output text
}
TASK_DEF_ARN="$(register "$APP")"
WORKER_TASK_DEF_ARN="$(register "$WORKER")"
echo "registered: $TASK_DEF_ARN"
echo "registered: $WORKER_TASK_DEF_ARN"

step "4/7 Migrate the $ENV database (one-off task: alembic upgrade head)"
# Same subnets and firewall as the service, which Terraform set.
NETWORK="$(aws ecs describe-services --cluster "$CLUSTER" --services "$APP" --query 'services[0].networkConfiguration' --output json)"
MIGRATE_TASK="$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE --task-definition "$TASK_DEF_ARN" \
  --network-configuration "$NETWORK" --started-by deploy-migrate \
  --overrides '{"containerOverrides":[{"name":"api","command":["alembic","upgrade","head"]}]}' \
  --query 'tasks[0].taskArn' --output text)"
echo "started: $MIGRATE_TASK (waiting for it to finish...)"
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$MIGRATE_TASK"
read -r EXIT_CODE STOP_REASON < <(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$MIGRATE_TASK" \
  --query 'tasks[0].[containers[0].exitCode, stoppedReason]' --output text)
echo "--- migration log ---"
aws logs get-log-events --log-group-name "$LOG_GROUP" --log-stream-name "ecs/api/${MIGRATE_TASK##*/}" \
  --query 'events[].message' --output text 2>/dev/null | tr '\t' '\n' || echo "(no log yet)"
echo "---------------------"
# A failed migration stops here, before any task runs the new code (ADR-030 §4).
[[ "$EXIT_CODE" == 0 ]] || die "migration failed (exit $EXIT_CODE: $STOP_REASON); the service was not changed"

step "5/7 Roll the workers onto $SHORT"
# First, so the API (which no longer takes runs itself) never queues runs with no worker on the new code to take them.
# Keeps the count the scaling policy set (workers.tf); below `workers_min` (a first deploy) it starts that many.
WORKER_COUNT="$(deploy_count "$WORKER")"
[[ -n "$WORKER_COUNT" ]] && START_WORKERS=(--desired-count "$WORKER_COUNT") || START_WORKERS=()
# `${a[@]+...}`: expands an empty array safely under `set -u` in macOS's old bash 3.2.
aws ecs update-service --cluster "$CLUSTER" --service "$WORKER" --task-definition "$WORKER_TASK_DEF_ARN" \
  ${START_WORKERS[@]+"${START_WORKERS[@]}"} >/dev/null
# A busy worker is protected from being stopped, deploys included (ADR-038), so the old ones could hold the deploy
# for up to an hour. Once the new workers run, lift it on the old ones: they get SIGTERM and drain like the API (their
# runs get 100 s, then are marked interrupted, ADR-030 §3). Lifted again each round, in case one re-protected itself.
echo "waiting for the new workers to start, then retiring the old ones (up to ~10 min)..."
DEADLINE=$((SECONDS + 600))
while :; do
  read -r ROLLOUT RUNNING DESIRED DEPLOYMENTS < <(aws ecs describe-services --cluster "$CLUSTER" --services "$WORKER" \
    --query 'services[0].[deployments[?status==`PRIMARY`]|[0].rolloutState, deployments[?status==`PRIMARY`]|[0].runningCount, deployments[?status==`PRIMARY`]|[0].desiredCount, length(deployments)]' \
    --output text)
  [[ "$DEPLOYMENTS" == 1 && "$ROLLOUT" == COMPLETED ]] && break
  if (( DESIRED > 0 && RUNNING >= DESIRED )); then
    TASKS="$(aws ecs list-tasks --cluster "$CLUSTER" --service-name "$WORKER" --desired-status RUNNING --query taskArns --output text)"
    OLD_TASKS="$([[ -n "$TASKS" ]] && aws ecs describe-tasks --cluster "$CLUSTER" --tasks $TASKS \
      --query "tasks[?taskDefinitionArn!='$WORKER_TASK_DEF_ARN'].taskArn" --output text || true)"
    if [[ -n "$OLD_TASKS" ]]; then
      echo "retiring: $OLD_TASKS"
      aws ecs update-task-protection --cluster "$CLUSTER" --tasks $OLD_TASKS --no-protection-enabled >/dev/null
    fi
  fi
  (( SECONDS < DEADLINE )) || die "the workers didn't finish rolling in 10 min. Check: aws ecs describe-services --cluster $CLUSTER --services $WORKER"
  sleep 15
done
RUNNING_WORKER="$(aws ecs describe-services --cluster "$CLUSTER" --services "$WORKER" --query 'services[0].deployments[?status==`PRIMARY`].taskDefinition | [0]' --output text)"
[[ "$RUNNING_WORKER" == "$WORKER_TASK_DEF_ARN" ]] ||
  die "ECS rolled the workers back to $RUNNING_WORKER: the new ones never started. Logs: aws logs tail $WORKER_LOG_GROUP --since 15m"

step "6/7 Roll the API onto $SHORT"
# Keeps the count the scaling policies set (ecs.tf, ADR-082); below `api_min` (a first deploy) it starts that many.
API_COUNT="$(deploy_count "$APP")"
[[ -n "$API_COUNT" ]] && START_API=(--desired-count "$API_COUNT") || START_API=()
aws ecs update-service --cluster "$CLUSTER" --service "$APP" --task-definition "$TASK_DEF_ARN" \
  ${START_API[@]+"${START_API[@]}"} >/dev/null
echo "waiting for the new tasks to be healthy and the old ones to drain (up to ~5 min)..."
aws ecs wait services-stable --cluster "$CLUSTER" --services "$APP"
RUNNING="$(aws ecs describe-services --cluster "$CLUSTER" --services "$APP" --query 'services[0].deployments[?status==`PRIMARY`].taskDefinition | [0]' --output text)"
[[ "$RUNNING" == "$TASK_DEF_ARN" ]] || die "ECS rolled back to $RUNNING: the new tasks never got healthy. Logs: aws logs tail $LOG_GROUP --since 15m"

if [[ "$ENV" == staging ]]; then
  step "7/7 Mark this code as ready for production"
  # Production only deploys code that got this far on staging (step 2 of a prod deploy).
  add_tag "$DIGEST" "staged-$CODE"
else
  step "7/7 Check the health endpoint"
fi

echo
curl -fsS "https://$API_DOMAIN/health" && echo && echo "Deployed $SHORT to $ENV at https://$API_DOMAIN" ||
  echo "Deployed $SHORT to $ENV, but https://$API_DOMAIN/health didn't answer yet: DNS may still be spreading, try again in a minute"
