#!/usr/bin/env bash
# Run Terraform against one environment: `ENV=staging infra/terraform/tf.sh plan` (ADR-040). Each environment keeps
# its own `.terraform-<env>/` folder, set up by `bootstrap.sh`, so its backend always points at its own state file and
# staging's settings can never be applied to production's state. Commands that take variables get env/<env>.tfvars.
set -euo pipefail
source "$(dirname "$0")/../scripts/config.sh"
cd "$(dirname "$0")"

export TF_DATA_DIR=".terraform-$ENV"
[[ -d "$TF_DATA_DIR" ]] || die "$ENV isn't set up on this machine yet. Run: ENV=$ENV infra/terraform/bootstrap.sh"
[[ $# -gt 0 ]] || die "say what to run, e.g. ENV=$ENV $0 plan"

command="$1"
shift
case "$command" in
  plan | apply | destroy | import | refresh | console)
    exec terraform "$command" -var-file="env/$ENV.tfvars" "$@"
    ;;
  *) exec terraform "$command" "$@" ;;
esac
