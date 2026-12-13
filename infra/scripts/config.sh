# Shared settings for the infra scripts (ADR-030, ADR-031, ADR-040). Sourced, not run.
# Every script needs the environment: `ENV=staging infra/scripts/deploy.sh` or `ENV=prod ...`. There is no default,
# so production is never touched by accident. Override AWS_PROFILE or AWS_REGION from the environment if needed.

# Step out with a message on stderr.
die() { echo "error: $*" >&2; exit 1; }
# A step header, so the output reads as a checklist.
step() { echo; echo "==> $*"; }

# What differs per environment. Must match `infra/terraform/env/<env>.tfvars`.
case "${ENV:-}" in
  staging)
    API_DOMAIN=api-staging.hackerlab.network
    # Staging runs what is merged into `dev`; production runs what is merged into `main`.
    RELEASE_BRANCH=dev
    ;;
  prod)
    API_DOMAIN=api.hackerlab.network
    RELEASE_BRANCH=main
    ;;
  "") die "set ENV=staging or ENV=prod, e.g. ENV=staging $0" ;;
  *) die "unknown ENV '$ENV': use staging or prod" ;;
esac

export AWS_PROFILE="${AWS_PROFILE:-agentspace}"
# Singapore: the same region as Upstash Redis and Supabase Postgres. Must match `infra/terraform/variables.tf`.
export AWS_REGION="${AWS_REGION:-ap-southeast-1}"
export AWS_DEFAULT_REGION="$AWS_REGION"
# Print plain values, never open a pager.
export AWS_PAGER=""

# These names are made by Terraform (`infra/terraform/`, `local.name`).
NAME="agentspace-$ENV"
APP="$NAME-api"
WORKER="$NAME-worker"
CLUSTER="$NAME"
LOG_GROUP="/ecs/$NAME-api"
WORKER_LOG_GROUP="/ecs/$NAME-worker"
SECRET_PREFIX="$NAME/"
# One image repository for both environments, made by `bootstrap.sh`, so production reuses staging's image.
REPO=agentspace-api

# The account id, which also proves the profile works.
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)" ||
  die "AWS profile '$AWS_PROFILE' doesn't work. Run: aws configure --profile $AWS_PROFILE"
ECR_URI="$ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$REPO"
echo "environment: $ENV ($API_DOMAIN, AWS account $ACCOUNT_ID)"
