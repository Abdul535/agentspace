#!/usr/bin/env bash
# Tests `deploy-count.sh` without AWS: a stand-in `aws` answers how many tasks a service runs and its scaling
# minimum, and refuses any call it doesn't expect. Run by `pnpm check:infra` and CI.
set -euo pipefail
source "$(dirname "$0")/deploy-count.sh"

CLUSTER=agentspace-test
SERVICE=agentspace-test-api
# What the stand-in answers: the service's desired count, its scaling minimum ("None": no scaling target), and which
# read fails, if any.
COUNT=0
MINIMUM=None
FAILING=""
FAILURES=0

# As in `config.sh`.
die() {
  echo "error: $*" >&2
  exit 1
}

# The AWS CLI's answers to the two reads `deploy_count` makes, for exactly these arguments.
aws() {
  case "$*" in
    "ecs describe-services --cluster $CLUSTER --services $SERVICE --query services[0].desiredCount --output text")
      [[ "$FAILING" != describe-services ]] || return 255
      echo "$COUNT"
      ;;
    "application-autoscaling describe-scalable-targets --service-namespace ecs --resource-ids service/$CLUSTER/$SERVICE --query ScalableTargets[0].MinCapacity --output text")
      [[ "$FAILING" != describe-scalable-targets ]] || return 255
      echo "$MINIMUM"
      ;;
    *)
      echo "unexpected call: aws $*" >&2
      return 2
      ;;
  esac
}

# Checks case $1: a service running $2 tasks whose scaling minimum is $3 gets $4 from `deploy_count` ("" keeps its
# count, "stops" ends the deploy).
check() {
  local got
  COUNT="$2"
  MINIMUM="$3"
  # In a subshell, so a `die` ends only this call.
  got="$(deploy_count "$SERVICE" 2>/dev/null)" || got=stops
  if [[ "$got" == "$4" ]]; then
    echo "ok: $1"
  else
    echo "FAIL: $1: expected '$4', got '$got'" >&2
    FAILURES=$((FAILURES + 1))
  fi
}

check "a first deploy starts the scaling minimum" 0 2 2
check "a service the policies scaled out keeps its count" 5 2 ""
check "a service at its minimum keeps its count" 2 2 ""
check "a service below its minimum is raised to it" 1 2 2
check "with no scaling target, a first deploy starts one task" 0 None 1
check "with no scaling target, a running service keeps its count" 1 None ""
check "a service that doesn't exist stops the deploy" None 2 stops
FAILING=describe-services
check "a failed read of the count stops the deploy, never shrinking the service" 5 2 stops
FAILING=describe-scalable-targets
check "a failed read of the minimum stops the deploy" 5 None stops

if ((FAILURES > 0)); then
  echo "$FAILURES failed" >&2
  exit 1
fi
