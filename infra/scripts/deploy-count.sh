# How many tasks a deploy starts a service with (ADR-082). Sourced by `deploy.sh` after `config.sh` (for `die` and
# `CLUSTER`); tested without AWS by `deploy-count.test.sh`.

# Prints the task count a deploy sets for ECS service $1, or nothing to keep the count it has: between deploys the
# scaling policies own it. A service below its scaling minimum (the first deploy: Terraform creates services with 0
# tasks) gets the minimum; one with no scaling target yet gets at least 1, as before ADR-082. Any failed read stops the
# deploy, so a broken AWS login can never shrink a busy service to its minimum.
deploy_count() {
  local service="$1" current minimum
  current="$(aws ecs describe-services --cluster "$CLUSTER" --services "$service" \
    --query 'services[0].desiredCount' --output text)" || die "couldn't read how many tasks $service runs"
  minimum="$(aws application-autoscaling describe-scalable-targets --service-namespace ecs \
    --resource-ids "service/$CLUSTER/$service" --query 'ScalableTargets[0].MinCapacity' --output text)" ||
    die "couldn't read the scaling minimum of $service"
  [[ "$current" =~ ^[0-9]+$ ]] || die "$service has no task count ('$current'): has Terraform created it?"
  # The CLI prints None when the service has no scaling target.
  if [[ "$minimum" == None ]]; then
    minimum=1
  fi
  [[ "$minimum" =~ ^[0-9]+$ ]] || die "$service has no scaling minimum ('$minimum')"
  if ((current < minimum)); then
    echo "$minimum"
  fi
}
