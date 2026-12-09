#!/usr/bin/env bash
# Deploy the API and the workers (ADR-030, ADR-031, ADR-038): build the image, push it to ECR, copy each service's
# latest task definition with the new image, run the migrations as a one-off task, then roll the workers and the API.
# Terraform (`infra/terraform/`) must have been applied and the secrets set (`set-secrets.sh`) first.
set -euo pipefail
source "$(dirname "$0")/config.sh"
cd "$(git rev-parse --show-toplevel)"

# The image is tagged with the commit, so every deploy can be traced back to its code.
[[ -z "$(git status --porcelain)" || "${ALLOW_DIRTY:-}" == 1 ]] ||
  die "uncommitted changes would be deployed untraceably; commit them, or set ALLOW_DIRTY=1"
TAG="$(git rev-parse --short HEAD)$([[ -n "$(git status --porcelain)" ]] && echo -dirty || true)"
IMAGE="$ECR_URI:$TAG"

step "1/6 Build $IMAGE"
# ARM64 to match the task definition's runtimePlatform (ecs.tf).
docker build --platform linux/arm64 -t "$IMAGE" apps/api

step "2/6 Push to ECR"
aws ecr get-login-password | docker login --username AWS --password-stdin "${ECR_URI%%/*}" >/dev/null
docker push "$IMAGE"

step "3/6 Register task definitions with the new image"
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

step "4/6 Migrate the database (one-off task: alembic upgrade head)"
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

step "5/6 Roll the workers onto $TAG"
# First, so the API (which no longer takes runs itself) never queues runs with no worker on the new code to take them.
# 0 tasks only before the first deploy; after that the scaling policy owns the count (workers.tf).
WORKER_COUNT="$(aws ecs describe-services --cluster "$CLUSTER" --services "$WORKER" --query 'services[0].desiredCount' --output text)"
[[ "$WORKER_COUNT" == 0 ]] && START_ONE=(--desired-count 1) || START_ONE=()
# `${a[@]+...}`: expands an empty array safely under `set -u` in macOS's old bash 3.2.
aws ecs update-service --cluster "$CLUSTER" --service "$WORKER" --task-definition "$WORKER_TASK_DEF_ARN" \
  ${START_ONE[@]+"${START_ONE[@]}"} >/dev/null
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

step "6/6 Roll the API onto $TAG"
# desired-count 1 also starts the very first task: Terraform creates the service with 0 (ecs.tf).
aws ecs update-service --cluster "$CLUSTER" --service "$APP" --task-definition "$TASK_DEF_ARN" --desired-count 1 >/dev/null
echo "waiting for the new task to be healthy and the old one to drain (up to ~5 min)..."
aws ecs wait services-stable --cluster "$CLUSTER" --services "$APP"
RUNNING="$(aws ecs describe-services --cluster "$CLUSTER" --services "$APP" --query 'services[0].deployments[?status==`PRIMARY`].taskDefinition | [0]' --output text)"
[[ "$RUNNING" == "$TASK_DEF_ARN" ]] || die "ECS rolled back to $RUNNING: the new task never got healthy. Logs: aws logs tail $LOG_GROUP --since 15m"

echo
curl -fsS "https://$API_DOMAIN/health" && echo && echo "Deployed $TAG to https://$API_DOMAIN" ||
  echo "Deployed $TAG, but https://$API_DOMAIN/health didn't answer yet: DNS may still be spreading, try again in a minute"
