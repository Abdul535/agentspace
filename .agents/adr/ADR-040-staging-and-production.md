# ADR-040 — Two environments: staging (`dev`) and production (`main`), built once

- **Status:** Accepted; its staging environment on AWS superseded by ADR-060 (staging runs on a VPS)
- **Date:** 2026-12-13
- **Deciders:** project owner

## Context
ADR-031 built one environment, production, in one Terraform root with hard-coded names (`agentspace`,
`agentspace-api`, secrets under `agentspace/`, state at `agentspace/prod.tfstate`). Every merge into `dev` would go
straight to real users. We want a place to try a release on real AWS, with real Supabase and Upstash, before
users see it. Nothing has been applied in AWS yet, so renaming every resource costs nothing: no state to move, no
`moved` blocks.

The owner decided the branches: **`dev` is staging and `main` is production.** PRs merge into `dev`, which deploys
to staging; a release PR from `dev` into `main` deploys to production.

CompanyOS (`infra/GITOPS.md`, `infra/terraform/environments/*/backend.tf`, `.github/workflows/deploy-prod.yml`):
- one branch, API domain and state file per environment;
- production never rebuilds. Its `retag-images` job takes the image staging built from the exact promoted commit,
  refuses a tag that isn't pinned to a commit, and checks the digest matches.

## Decision
**In one line:** one Terraform root takes `env` (`staging` | `prod`) from `env/<env>.tfvars` and keeps one state file
per environment; staging builds the image once and production runs that same image, by digest.

1. **Names.** `local.name = "agentspace-${var.env}"` starts every name: cluster `agentspace-staging`, services
   `agentspace-staging-api` and `-worker`, log groups `/ecs/agentspace-staging-api`, secrets
   `agentspace-staging/<NAME>`, load balancer, target group, security groups, IAM roles, SNS topic, alarm, scaling
   policy, Daytona sandbox prefix. The default tag `env` is `var.env`.
2. **One root, a `.tfvars` file per environment, no modules.** `env/prod.tfvars` (`api`, production's Supabase,
   `workers_max = 4`) and `env/staging.tfvars` (`api-staging`, its own Supabase, `workers_max = 1`). The two
   environments are the same shape and differ only in values, which is what variables are for.
3. **A state file per environment**, `agentspace/<env>.tfstate` in the existing bucket, passed by
   `ENV=<env> bootstrap.sh` as `-backend-config`. Each environment also gets its own Terraform data folder
   (`.terraform-<env>/`), and `infra/terraform/tf.sh` sets it and adds the matching `.tfvars`. So staging's values
   can't be planned against production's state by a forgotten `init -reconfigure`.
4. **`supabase_url` has no default.** Staging's file holds a placeholder (`https://SET-ME.supabase.co`), and
   validations refuse to plan with it, with a malformed URL, or with production's project for staging.
5. **Worker metrics per environment.** The workers' CloudWatch namespace was hard-coded to `agentspace`, so
   staging's queue would have scaled production's workers. It is now a setting
   (`AGENTSPACE_WORKER_METRICS_NAMESPACE`, default `agentspace`), set to `local.name`. The scaling policy and alarm
   read the same namespace.
6. **One shared image repository** (`agentspace-api`), made by `bootstrap.sh` like the state bucket, because it
   belongs to the account rather than to one environment's state. Tags are immutable. Lifecycle: keep the last 20
   `prod-` images and the last 50 others; an image kept by the first rule can't be removed by the second.
7. **Build once, deploy twice** (`infra/scripts/deploy.sh`, `ENV` required, no default):
   - Every deploy needs a clean checkout whose commit is on `origin/<branch>`: `dev` for staging, `main` for
     production. `STAGING_ANY_COMMIT=1` lets staging run any commit on purpose; production has no escape hatch.
   - The image is keyed by the **API's code**, the git tree hash of `apps/api` (the whole Docker build context),
     not the commit. A release PR's merge commit into `main` is a new commit with the same code, so it still finds
     the image. A change only to the web app reuses the image instead of rebuilding it.
   - Staging builds `build-<tree>` (or reuses it), deploys it by digest, and only after ECS reports the API healthy
     adds `staged-<tree>`.
   - Production never builds. It requires `staged-<tree>`; with none it stops: "deploy it to staging first". It adds
     `prod-<tree>` (so the cleanup keeps it) and deploys that digest. `put-image --image-digest` makes ECR refuse a
     re-tag whose manifest isn't byte for byte the one it has.
8. **Migrations per environment.** Unchanged: each deploy runs `alembic upgrade head` as a one-off task in that
   environment's cluster, with that environment's database secret.
9. **Each environment has its own `AGENTSPACE_SECRET_KEY`**, with `prevent_destroy`, so a copy of one database
   can't decrypt the other's saved keys.

Deploys stay manual from a laptop. GitHub Actions deploys are a later step.

## Alternatives considered
- **Separate AWS accounts per environment.** The strongest wall: a staging mistake can't touch production, and IAM
  is simpler. But it needs AWS Organizations, a second set of credentials, and cross-account image pulls, all
  extra work for one owner. Different names in one account, plus per-environment state, are enough for now.
- **Vercel previews only, no AWS staging.** Free, and every PR gets a web preview. But the previews would call
  production's API and database, so nothing tests the backend, the migrations or the deploy itself.
- **Terraform modules, one root per environment** (CompanyOS's `environments/<env>/`). Each root is explicit and
  can differ freely. But our two environments are the same shape, and modules would double the wiring for nothing.
  Modules become worth it when the environments differ in shape (say, staging without the alarm).
- **Terraform workspaces.** Built in, but the active workspace is invisible state on the laptop: easy to apply to
  the wrong one. A folder per environment set by `tf.sh` has the same effect, and the env is in every command.
- **Rebuild the image for production.** Simpler scripts, but production would run bytes no one tested: a new base
  image or dependency could slip in between the two builds.
- **One image repository per environment.** Each environment fully its own, but production would have to copy
  staging's image across, and "same image" becomes a digest check instead of a fact.
- **Key the image by commit.** Matches CompanyOS. But our release PR merges `dev` into `main` with a new merge
  commit, which staging never built, so production would always refuse.

## Consequences
- **Cost roughly doubles:** staging at rest is the same as production at rest, about +$55–65 a month (load
  balancer ~$18, one API task and one worker ~$12 each, public IPv4 ~$15, secrets ~$2). Plus a second Supabase
  project (free tier, or about $10 a month of compute on a paid org) and a second Upstash database (free tier fits).
- Every infra command needs `ENV=staging` or `ENV=prod`; nothing defaults to production.
- Production can only run code that was healthy on staging. A hotfix also goes through `dev` and staging first.
- The owner sets up staging's Supabase project, Upstash database and Vercel `API_URL` by hand (`infra/README.md`).
- After the first `ENV=<env> bootstrap.sh`, Terraform runs through `infra/terraform/tf.sh`, not bare `terraform`.
- ADR-031's "one root, no modules; one environment (prod)" is superseded by this ADR; the rest of ADR-031 stands.
