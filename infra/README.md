# API on AWS: setup and deploy runbook

How the API runs in production (ADR-030, ADR-031, ADR-038): one Docker image, two ECS Fargate services in
Singapore (`ap-southeast-1`). The **API** (one task, behind a load balancer at `https://api.hackerlab.network`)
answers requests and queues runs. The **workers** (1–4 tasks, scaled on the run queue) take the runs and drive the
agent. Postgres is Supabase, Redis is Upstash, and the web app is on Vercel.

```
browser → Vercel (web) → /api/* → Cloudflare DNS (grey cloud) → ALB :443 → API task :8000 → Supabase + Upstash
                                                                     worker tasks (no HTTP) → Supabase + Upstash
```

There are two tools, each with its own job:

| Path | Job | When |
|---|---|---|
| `terraform/` | Builds the pieces that rarely change: network, load balancer, certificate, Cloudflare records, roles, secret boxes, cluster, services, worker scaling and alarm. | Once, then whenever you change a `.tf` file |
| `scripts/set-secrets.sh` | Puts the secret values in their boxes, with hidden input. | Once, and when a secret changes |
| `scripts/deploy.sh` | Ships the code: build → push → migrate → roll workers → roll API → check `/health`. | Every release |

Terraform owns the house, and `deploy.sh` swaps the furniture: Terraform never touches which image runs.

Cost: about $55–65 a month at rest. That covers the load balancer (~$18), the API task and one worker task (0.5 vCPU
/ 1 GiB ARM, ~$12 each), public IPv4 addresses (~$15), three secrets ($1.20) and the state bucket (cents). Each extra
worker under load adds ~$12 a month for the time it runs (`workers_max` caps it at 4).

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
4. **The two connection URLs** at hand. `set-secrets.sh` asks for them:
   - `AGENTSPACE_DATABASE_URL`: in Supabase, go to Connect → **Session pooler** (port 5432, not the direct
     connection: Fargate has no IPv6), and change `postgresql://` to `postgresql+asyncpg://`.
   - `AGENTSPACE_REDIS_URL`: the Upstash `rediss://default:…@….upstash.io:6379` URL.

## First-time setup

```sh
export AWS_PROFILE=agentspace CLOUDFLARE_API_TOKEN=...   # in this terminal only
infra/terraform/bootstrap.sh            # makes the state bucket, runs `terraform init`
cd infra/terraform
terraform plan                          # read it: about 30 things to add, nothing to change or destroy
terraform apply                         # type "yes"; the certificate takes a few minutes
cd ../..
infra/scripts/set-secrets.sh            # asks for the database and Redis URLs, generates the secret key
infra/scripts/deploy.sh                 # the first deploy starts the first task
```

**Never replace or delete `agentspace/AGENTSPACE_SECRET_KEY`.** It encrypts users' saved provider keys: a new one
makes them all unreadable (ADR-030 §7). Terraform refuses to destroy its box, and `set-secrets.sh` refuses to
replace it.

## Every deploy

Run it from a clean, committed checkout of the code you want to ship, normally `dev` after a merge:

```sh
infra/scripts/deploy.sh
```

1. **Build** the image for ARM64, tagged with the commit (`abc1234`).
2. **Push** it to ECR.
3. **Register** task definitions for the API and the workers: a copy of each latest one (Terraform's settings) with
   the new image.
4. **Migrate**: a one-off task runs `alembic upgrade head` and the script prints its log. **If it fails, the deploy
   stops here** and the running service is untouched.
5. **Roll the workers** first, so runs the API queues always have a worker to take them:
   - ECS starts the new workers.
   - A busy worker protects itself from being stopped (ADR-038), which would hold the deploy for up to an hour.
     Once the new workers run, the script lifts that on the old ones (`retiring: …`). They stop taking runs, their
     runs get 100 s, and any still going are marked interrupted, so their users see "press Continue".
   - If the new workers never start, ECS rolls back and the script stops before touching the API.
6. **Roll the API**:
   - ECS starts the new task. Once `/health` passes, the load balancer sends it new requests.
   - The old task gets up to 120 s for its open streams, then 100 s for running replies, before it stops (ADR-030 §3).
   - If the new task never gets healthy, ECS rolls back to the old one by itself, and the script says so.

A deploy takes about 5–8 minutes, most of it waiting for the old task to drain.

### Migrations must be safe for the old code

For a few minutes, the old and new servers both use the migrated database. So a migration may only **add**: a new
table, a new nullable column, a new index. To remove or rename something, do it in two deploys:

1. Deploy code that no longer uses the old column.
2. Deploy the migration that drops it.

## Changing the setup

Edit the `.tf` files and run `terraform plan`, then `terraform apply`, from `infra/terraform/`. Don't change things
in the AWS console: the next `apply` puts them back.

- **A new setting or secret** for the API and workers: edit `local.app_environment` in `ecs.tf` (and `secrets.tf`),
  apply, run `set-secrets.sh` if you added a secret, then deploy. The new task definitions only go live on the next
  deploy.
- **Turning the workers on** (once, ADR-038): `terraform apply`, then `deploy.sh` **right away**. Between the two,
  the new worker tasks fail to start (no image yet) and the alarm fires; that's harmless, because the running API
  still takes runs itself until the deploy.
- **Alarm email:** `terraform apply -var alert_email=you@example.com`, then click the link AWS emails you.
- **More or fewer workers:** `-var workers_max=8` (or `workers_min`, `worker_slots`).
- **Tracing:** `terraform apply -var langfuse_enabled=true`, then run `set-secrets.sh` and deploy.
- **A sandbox per session** (ADR-035): `terraform apply -var sandboxes_enabled=true`, then run `set-secrets.sh`
  (it asks for the Daytona API key, from the Daytona dashboard's Keys page) and deploy. Files then live in each
  session's sandbox and survive deploys, and `bash` is on for every user.

## After the first deploy

- **Vercel:** create the project from this repo with root directory `apps/web`, and set
  `API_URL=https://api.hackerlab.network`.
- **Supabase:** go to Auth → URL Configuration and add the Vercel URL to the redirect URLs.
- Check that a long reply streams through Vercel's rewrite without being cut (ADR-030 §8).

## When something goes wrong

With `export AWS_PROFILE=agentspace AWS_REGION=ap-southeast-1` set:

| What | How |
|---|---|
| See live logs | `aws logs tail /ecs/agentspace-api --follow`, workers: `aws logs tail /ecs/agentspace-worker --follow` |
| How many workers, how busy? | `aws ecs describe-services --cluster agentspace --services agentspace-worker --query 'services[0].[desiredCount,runningCount]'`; the queue: CloudWatch → Metrics → `agentspace` |
| Alarm `agentspace-runs-waiting` | Runs waited over a minute, or no worker reports at all. Check the worker logs; a full house at `workers_max` means raising it |
| Is it up? | `curl https://api.hackerlab.network/health` |
| Roll back the code | `aws ecs list-task-definitions --family-prefix agentspace-api --sort DESC --max-items 3`, then `aws ecs update-service --cluster agentspace --service agentspace-api --task-definition agentspace-api:<previous number>` |
| Restart the task | `aws ecs update-service --cluster agentspace --service agentspace-api --force-new-deployment` (workers: `--service agentspace-worker`; protected busy ones wait until idle, up to an hour) |
| Change a secret | `infra/scripts/set-secrets.sh AGENTSPACE_REDIS_URL` (asks for the new value), then restart the task |
| Bad `terraform apply` | The state bucket is versioned: an older state can be restored from the S3 console |

A rollback only rolls back the code, not the database. That's one more reason a migration only adds: the old code
still works on the new tables.

## What's left out on purpose

- **No NAT gateway.** The task gets a public IP to reach ECR, Supabase and Upstash. Its firewall only lets the load
  balancer in on port 8000.
- **No API autoscaling.** One API task: it only answers requests and serves streams, which one task holds for now.
  The workers scale (ADR-038).
- **Deploys still cut long runs.** A worker's runs get 100 s on a deploy, then are marked interrupted. Durable runs
  (ADR-014 step 54) are the fix.
- **No CI.** Terraform and deploys run from a laptop. `terraform fmt`/`validate` aren't in `pnpm check` yet.
