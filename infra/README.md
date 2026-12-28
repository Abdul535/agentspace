# API on AWS: setup and deploy runbook

How the API runs on AWS (ADR-030, ADR-031, ADR-038, ADR-040): one Docker image, two ECS Fargate services in
Singapore (`ap-southeast-1`). The **API** (2 tasks or more, scaled on CPU and open streams, behind a load balancer)
answers requests, serves streams and queues runs. The **workers** (scaled on the run queue) take the runs and drive the
agent. Postgres is Supabase, Redis is Upstash, and
the web app is on Vercel.

**Staging now runs on a VPS, not AWS** (ADR-060): see [`vps/README.md`](vps/README.md). What follows covers
production; its staging parts no longer apply.

**New AWS account, or removing everything?** Follow [`first-deploy.md`](first-deploy.md): a step-by-step first deploy
of both environments, and how to tear it all down.

```
browser → Vercel (web) → /api/* → Cloudflare DNS (grey cloud) → ALB :443 → API task :8000 → Supabase + Upstash
                                                                     worker tasks (no HTTP) → Supabase + Upstash
```

There are two tools, each with its own job:

| Path | Job | When |
|---|---|---|
| `terraform/` (run through `tf.sh`) | Builds the pieces that rarely change: network, load balancer, certificate, Cloudflare records, roles, secret boxes, cluster, services, API and worker scaling, alarms. | Once, then whenever you change a `.tf` file |
| `scripts/set-secrets.sh` | Puts the secret values in their boxes, with hidden input. | Once, and when a secret changes |
| `scripts/deploy.sh` | Ships the code: build (staging) or reuse staging's image (production) → migrate → roll workers → roll API → check `/health`. | Every release |

Terraform owns the house, and `deploy.sh` swaps the furniture: Terraform never touches which image runs.

Cost: about $70–80 a month at rest **per environment**, so $140–160 for both. Each covers the load balancer (~$18),
two API tasks and one worker task (0.5 vCPU / 1 GiB ARM, ~$12 each), public IPv4 addresses (~$19) and the secrets
(~$2); the state bucket and image repository cost cents. Each extra API or worker task under load adds ~$16 a month
for the time it runs (`api_max` caps the API at 6 in production, 4 in staging; `workers_max` the workers at 4 and 1).

## Two environments

Think of **staging** as the dress rehearsal and **production** as the real show. Every change plays on staging
first; only what went well there can go to production, and it goes as **the very same image**, not a rebuild.

| | Staging | Production |
|---|---|---|
| Branch | `dev` | `main` |
| API | `https://api-staging.hackerlab.network` | `https://api.hackerlab.network` |
| Web (Vercel) | Preview deployment of `dev` | Production deployment (`main`) |
| Supabase project | its own staging project | `pahaqzlwyfalonosbxxd` |
| Upstash Redis | its own staging database (same region) | the production database |
| Terraform values | `infra/terraform/env/staging.tfvars` | `infra/terraform/env/prod.tfvars` |
| Terraform state | `s3://agentspace-tfstate-<account>/agentspace/staging.tfstate` | `.../agentspace/prod.tfstate` |
| AWS names | `agentspace-staging`, `agentspace-staging-api`, `-worker`, secrets `agentspace-staging/…` | `agentspace-prod`, `agentspace-prod-api`, `-worker`, secrets `agentspace-prod/…` |
| Workers | 1 | 1–4 |

Every command below takes the environment: `ENV=staging` or `ENV=prod`. There is no default, so nothing touches
production unless you say `prod`. Both share one AWS account, one state bucket and one image repository
(`agentspace-api`).

### The release flow

```
feature branch ──PR──▶ dev ──deploy──▶ staging ──check it──▶ release PR dev → main ──deploy──▶ production
                               (builds the image)                                  (reuses that image)
```

1. Merge PRs into `dev` as today.
2. Deploy `dev` to staging: `git switch dev && git pull && ENV=staging infra/scripts/deploy.sh`. It builds the
   image, and once staging is healthy marks it "staged".
3. Try it on staging (the Vercel preview of `dev`).
4. Open a release PR from `dev` into `main` (`gh pr create --base main --head dev`) and merge it.
5. Deploy `main` to production: `git switch main && git pull && ENV=prod infra/scripts/deploy.sh`. It doesn't
   build: it finds the image staging ran for the same code and deploys it.

A hotfix goes the same way: into `dev`, through staging, then a release PR. Production refuses code that never ran
on staging.

## What you need first

1. **An AWS CLI profile named `agentspace`** with admin rights:
   - In the console, go to IAM → Users → Create user `agentspace-deploy` and attach `AdministratorAccess`.
   - On that user, open Security credentials → Create access key → CLI.
   - Then:
     ```sh
     aws configure --profile agentspace   # region ap-southeast-1, output json
     aws sts get-caller-identity --profile agentspace
     ```
2. **A Cloudflare API token:**
   - In Cloudflare, go to My Profile → API Tokens → Create Token → "Edit zone DNS" template.
   - Zone Resources: Include → Specific zone → `hackerlab.network`.
   - Keep it in your shell only: `export CLOUDFLARE_API_TOKEN=...`. Never commit it.
3. **Tools:** `brew install hashicorp/tap/terraform`, Docker Desktop running, plus `jq` and `openssl` (already on
   macOS or Homebrew).
4. **The two connection URLs of the environment you're setting up** at hand. `set-secrets.sh` asks for them:
   - `AGENTSPACE_DATABASE_URL`: in Supabase, go to Connect → **Session pooler** (port 5432, not the direct
     connection: Fargate has no IPv6), and change `postgresql://` to `postgresql+asyncpg://`. The tasks reach the
     transaction pooler on the same host's port 6543 by themselves (ADR-081).
   - `AGENTSPACE_REDIS_URL`: the Upstash `rediss://default:…@….upstash.io:6379` URL.

## Things only the owner can do

These need a person at a dashboard. Do them once, before the first-time setup of each environment.

- [ ] **Staging Supabase project:** create a new project in Singapore (`ap-southeast-1`), named `agentspace-staging`.
  - Put its Project URL (Project Settings → API) in `infra/terraform/env/staging.tfvars` as `supabase_url`, and
    commit it. `plan` refuses to run until you do.
  - Keep its **Session pooler** connection URL for `set-secrets.sh` (see "What you need first").
  - Auth → URL Configuration: set the Site URL to the staging web URL, and add each web URL that signs in to staging
    (the Vercel preview URL of `dev`, `https://*-<team>.vercel.app/**` for previews, `http://localhost:3000/**`).
  - Recreate the sign-in providers production has (Auth → Providers).
- [ ] **Staging Upstash Redis:** create a second database in the same region as production's (Singapore), named
  `agentspace-staging`, and keep its `rediss://` URL for `set-secrets.sh`.
- [ ] **Vercel `API_URL` per environment** (Project → Settings → Environment Variables):
  - Production (`main`): `API_URL=https://api.hackerlab.network`.
  - Preview (every other branch, `dev` included): `API_URL=https://api-staging.hackerlab.network`, so no preview
    ever reaches production's data.
  - Set Vercel's Production Branch to `main` (Settings → Git) once `main` exists.
  - The same split for `NEXT_PUBLIC_SUPABASE_URL` and `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`: production's project
    for Production, the staging project's (Project Settings → API) for Preview.
  - The terminal (ADR-062) is a WebSocket, which Vercel's rewrite can't carry, so the browser connects to the
    API directly: `NEXT_PUBLIC_API_WS_URL=wss://api.hackerlab.network` for Production and
    `wss://api-staging.hackerlab.network` for Preview. Only the host: the web app adds `/terminal/connect` itself.
    Chat streams don't need this: they pass through the rewrite whole
    (`.agents/learnings/vercel-120s-limit-does-not-cut-streams.md`).
    Set the API's `AGENTSPACE_PUBLIC_WEB_URL` to the web app's URL so it refuses
    sockets opened from other sites; it must match exactly, so on staging open the branch's stable preview URL
    (`<project>-git-dev-<team>.vercel.app`), not a per-deploy one. Caddy and the ALB pass WebSockets as they are.
- [ ] **Create the `main` branch from `dev`** once this change is merged: `git push origin origin/dev:refs/heads/main`.
  Then protect it in GitHub like `dev`.
- [ ] **Run the setup below, per environment:** bootstrap, plan/apply, set-secrets, deploy. Staging first.

## First-time setup (per environment)

Staging first, then production. With `ENV=staging` (or `ENV=prod`) in front of each command:

```sh
export AWS_PROFILE=agentspace CLOUDFLARE_API_TOKEN=...   # in this terminal only
export ENV=staging                                       # or prod
infra/terraform/bootstrap.sh        # the state bucket and image repository (once per account), `terraform init` for $ENV
infra/terraform/tf.sh plan          # read it: about 30 things to add, nothing to change or destroy
infra/terraform/tf.sh apply         # type "yes"; the certificate takes a few minutes
infra/scripts/set-secrets.sh        # asks for $ENV's database and Redis URLs, generates its secret key
infra/scripts/deploy.sh             # the first deploy starts the first tasks
```

- **Always run Terraform through `infra/terraform/tf.sh`**, never bare `terraform`. It uses the environment's own
  folder (`.terraform-<env>/`, pointing at its own state file) and its `.tfvars`, so staging's values can never be
  applied to production. `tf.sh output`, `tf.sh state list` and the rest work too.
- Production's first deploy needs staging to have run the same code first, so deploy `dev` to staging, release it
  to `main`, then deploy production.

**Never replace or delete `agentspace-<env>/AGENTSPACE_SECRET_KEY`.** It encrypts users' saved provider keys: a new
one makes them all unreadable (ADR-030 §7). Each environment has its own. Terraform refuses to destroy its box, and
`set-secrets.sh` refuses to replace it.

## Every deploy

Run it from a clean checkout of the branch the environment runs, after `git pull`:

```sh
git switch dev && git pull && ENV=staging infra/scripts/deploy.sh   # staging
git switch main && git pull && ENV=prod infra/scripts/deploy.sh     # production
```

1. **Check the commit.** The checkout must be clean, and the commit must be on `origin/dev` (staging) or
   `origin/main` (production), or the script stops and says why.
   - To try a branch on staging on purpose: `STAGING_ANY_COMMIT=1 ENV=staging infra/scripts/deploy.sh`. Use it
     rarely: staging then runs code that isn't on `dev`, until the next deploy. Production has no such switch.
2. **The image.** It is named after the API's code (`build-<tree>`: the git hash of the `apps/api` folder), not the
   commit, so a merge commit with the same code still finds it.
   - **Staging** builds it for ARM64 and pushes it to ECR, or reuses it if the same code was built before.
   - **Production never builds.** It looks for `staged-<tree>`, which staging adds only after it ran that code
     healthily. If it's missing, it stops: "deploy it to staging first". It then adds `prod-<tree>`, so ECR's
     cleanup keeps it.
   - Tasks run the image by its digest (`agentspace-api@sha256:…`): exactly the bytes staging ran.
3. **Register** task definitions for the API and the workers: a copy of each latest one (Terraform's settings) with
   the image.
4. **Migrate** this environment's database: a one-off task runs `alembic upgrade head` and the script prints its
   log. **If it fails, the deploy stops here** and the running service is untouched.
5. **Roll the workers** first, so runs the API queues always have a worker to take them:
   - ECS starts the new workers.
   - A busy worker protects itself from being stopped (ADR-038), which would hold the deploy for up to an hour.
     Once the new workers run, the script lifts that on the old ones (`retiring: …`). They stop taking runs, their
     runs get 100 s, and any still going are marked interrupted, so their users see "press Continue".
   - If the new workers never start, ECS rolls back and the script stops before touching the API.
6. **Roll the API**, keeping the number of tasks the scaling policies set (the first deploy starts `api_min`, 2):
   - ECS starts the new tasks. Once `/health` passes, the load balancer sends them new requests.
   - The old tasks keep their open streams for up to 120 s, then stop within 5 s; the browser resumes any stream
     still open on a new task (ADR-030 §3, ADR-082).
   - If the new tasks never get healthy, ECS rolls back to the old ones by itself, and the script says so.
7. **Staging only: mark the code as staged**, so production may deploy it. Then both check `/health`.

A deploy takes about 5–8 minutes, most of it waiting for the old tasks to drain.

### Migrations must be safe for the old code

For a few minutes, the old and new servers both use the migrated database. So a migration may only **add**: a new
table, a new nullable column, a new index. To remove or rename something, do it in two deploys:

1. Deploy code that no longer uses the old column.
2. Deploy the migration that drops it.

## Changing the setup

Edit the `.tf` files (or an environment's `env/<env>.tfvars`), then run `ENV=<env> infra/terraform/tf.sh plan` and
`... tf.sh apply`. Apply to staging first, then production. Don't change things in the AWS console: the next
`apply` puts them back.

- **A new setting or secret** for the API and workers: edit `local.app_environment` in `ecs.tf` (and `secrets.tf`),
  apply, run `ENV=<env> set-secrets.sh` if you added a secret, then deploy. The new task definitions only go live on the next
  deploy.
- **Between the first apply and the first deploy** the worker tasks fail to start (no image yet) and the alarm
  fires; that's harmless. Deploy right after the first apply.
- **Alarm email, more or fewer workers, tracing, sandboxes:** set the variable in `env/<env>.tfvars` and commit it,
  so the setting is written down: `alert_email = "you@example.com"` (then click the link AWS emails you),
  `workers_max = 8` (or `workers_min`, `worker_slots`), `api_max = 4` (or `api_min`; ADR-082).
- **Tracing:** `langfuse_enabled = true`, apply, then run `set-secrets.sh` and deploy.
- **Error reporting** (ADR-096): `sentry_dsn = "<the agentspace-api project's DSN>"`, apply, and deploy. The web
  app's settings are on Vercel: see ADR-096, "Owner steps".
- **Database connections** (ADR-081, `database.tf`): more workers or API tasks, or a bigger `db_pool_size`, count
  against what the project's poolers serve, and `plan` stops with the numbers when a deploy's tasks could need more.
  Each task's pool goes through the transaction pooler (`db_transaction_pooler`); its heartbeat and the migrations
  use the session pooler. If the project's Pool Size or Max Client Connections (Supabase → Database → Settings →
  Connection pooling) aren't 15 and 200, set `db_session_clients` and `db_transaction_clients` to them.
- **A sandbox per session** (ADR-035): `sandboxes_enabled = true`, apply, then deploy. There is no
  Daytona secret: each user saves their own key in the app and pays for their sandboxes (ADR-072). Files then live in each
  session's sandbox and survive deploys, and `bash` is on for every user.

## After the first deploy

- **Vercel:** create the project from this repo with root directory `apps/web`, and set `API_URL` per environment
  (see "Things only the owner can do").
- **Supabase:** in each project, go to Auth → URL Configuration and add that environment's web URLs to the redirect
  URLs.
- Check that a long reply streams through Vercel's rewrite without being cut (ADR-030 §8), on both.

## When something goes wrong

With `export AWS_PROFILE=agentspace AWS_REGION=ap-southeast-1 E=prod` set (or `E=staging`):

| What | How |
|---|---|
| See live logs | `aws logs tail /ecs/agentspace-$E-api --follow`, workers: `aws logs tail /ecs/agentspace-$E-worker --follow` |
| How many API tasks, how busy? | `aws ecs describe-services --cluster agentspace-$E --services agentspace-$E-api --query 'services[0].[desiredCount,runningCount]'`; their CPU in CloudWatch → ECS, their open streams in CloudWatch → Metrics → `agentspace-$E` → `OpenStreams` |
| How many workers, how busy? | `aws ecs describe-services --cluster agentspace-$E --services agentspace-$E-worker --query 'services[0].[desiredCount,runningCount]'`; the queue: CloudWatch → Metrics → `agentspace-$E` |
| Alarm `agentspace-$E-runs-waiting` | People's runs waited over a minute, or no worker reports at all. Check the worker logs; a full house at `workers_max` means raising it |
| Alarm `agentspace-$E-background-runs-waiting` | Scheduled runs or background tasks' results waited over 30 minutes: they use only part of each worker's slots (ADR-084). A full house at `workers_max` means raising it, or `AGENTSPACE_WORKER_BACKGROUND_SHARE` |
| Is it up? | `curl https://api.hackerlab.network/health` (staging: `https://api-staging.hackerlab.network/health`) |
| Roll back the code | `aws ecs list-task-definitions --family-prefix agentspace-$E-api --sort DESC --max-items 3`, then `aws ecs update-service --cluster agentspace-$E --service agentspace-$E-api --task-definition agentspace-$E-api:<previous number>` (same for `-worker`) |
| Restart the tasks | `aws ecs update-service --cluster agentspace-$E --service agentspace-$E-api --force-new-deployment` (workers: `--service agentspace-$E-worker`; protected busy ones wait until idle, up to an hour) |
| Change a secret | `ENV=$E infra/scripts/set-secrets.sh AGENTSPACE_REDIS_URL` (asks for the new value), then restart the tasks |
| "never ran on staging" | Production found no `staged-` image for this code. Deploy the same code to staging first (`dev`), or check that `main` has nothing `dev` lacks |
| "isn't on origin/main" | You're deploying a commit that isn't merged into `main`. `git switch main && git pull` |
| Bad `tf.sh apply` | The state bucket is versioned: an older state can be restored from the S3 console |
| `max clients reached` in the logs | More connections than a Supabase pooler serves: check `db_session_clients` and `db_transaction_clients` against the project's pooler settings (ADR-081) |
| `ESESSIONLEAK` in the logs | A query left a setting on the session, which the transaction pooler refuses: make it last only the transaction (`SET LOCAL`, `pg_advisory_xact_lock`), ADR-081 |

A rollback only rolls back the code, not the database. That's one more reason a migration only adds: the old code
still works on the new tables.

## What's left out on purpose

- **No NAT gateway.** The task gets a public IP to reach ECR, Supabase and Upstash. Its firewall only lets the load
  balancer in on port 8000.
- **A scale-in cuts streams.** The API's streams on a task being removed (or replaced by a deploy) are cut, and the
  browser resumes them on another task with a short "reconnecting"; each cut logs an `Exception in ASGI application`
  on the stopping task (ADR-082).
- **Without sandboxes, a session's files are on one task's disk:** whichever API or worker task served the call. Turn
  on `sandboxes_enabled` (ADR-035) before relying on files.
- **Deploys still cut long runs.** A worker's runs get 100 s on a deploy, then are marked interrupted. Durable runs
  (ADR-014 step 54) are the fix.
- **No CI deploys.** Terraform and deploys run from a laptop; GitHub Actions deploys are a later step.
  `terraform fmt`/`validate` aren't in `pnpm check` yet.
- **One AWS account for both environments.** Different names and state files keep them apart; separate accounts
  are a stronger wall for later (ADR-040).
