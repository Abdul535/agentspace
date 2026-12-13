#!/usr/bin/env bash
# Set up an environment: `ENV=staging infra/terraform/bootstrap.sh` (ADR-031, ADR-040). Safe to re-run.
# Once per AWS account it makes what both environments share, which Terraform needs before it can run or which
# belongs to no one environment's state: the S3 bucket for the state files, and the image repository.
# Once per machine and environment it runs `terraform init` against that environment's own state file.
set -euo pipefail
source "$(dirname "$0")/../scripts/config.sh"
cd "$(dirname "$0")"

step "State bucket (shared)"
BUCKET="agentspace-tfstate-$ACCOUNT_ID"
if aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  echo "exists: s3://$BUCKET"
else
  aws s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration LocationConstraint="$AWS_REGION" >/dev/null
  # Versioning keeps every old state, so a bad apply or a deleted state can be undone.
  aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
  aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  echo "created: s3://$BUCKET (versioned, private)"
fi

step "Image repository $REPO (shared)"
if aws ecr describe-repositories --repository-names "$REPO" >/dev/null 2>&1; then
  echo "exists: $ECR_URI"
else
  aws ecr create-repository --repository-name "$REPO" >/dev/null
  echo "created: $ECR_URI"
fi
# Applied on every run, so the settings below are always what the repository has.
# Immutable tags: a tag, once pushed, always means the same image, so production runs exactly what staging ran.
aws ecr put-image-tag-mutability --repository-name "$REPO" --image-tag-mutability IMMUTABLE >/dev/null
aws ecr put-image-scanning-configuration --repository-name "$REPO" \
  --image-scanning-configuration scanOnPush=true >/dev/null
# Keep the last 20 production releases (to roll back to) and the last 50 other builds (staging's). An image kept by
# the first rule can't be removed by the second, so production's running image is never cleaned up from under it.
aws ecr put-lifecycle-policy --repository-name "$REPO" --lifecycle-policy-text '{
  "rules": [
    {"rulePriority": 1, "description": "keep the last 20 production releases",
     "selection": {"tagStatus": "tagged", "tagPrefixList": ["prod-"], "countType": "imageCountMoreThan", "countNumber": 20},
     "action": {"type": "expire"}},
    {"rulePriority": 2, "description": "keep the last 50 other images",
     "selection": {"tagStatus": "any", "countType": "imageCountMoreThan", "countNumber": 50},
     "action": {"type": "expire"}}
  ]
}' >/dev/null
echo "set: immutable tags, scan on push, keep 20 prod releases + 50 builds"

step "terraform init for $ENV (state: s3://$BUCKET/agentspace/$ENV.tfstate)"
# Its own data folder per environment, so `tf.sh` can't mix up the two state files.
export TF_DATA_DIR=".terraform-$ENV"
terraform init -backend-config="bucket=$BUCKET" -backend-config="key=agentspace/$ENV.tfstate"
echo
echo "Next: ENV=$ENV infra/terraform/tf.sh plan"
