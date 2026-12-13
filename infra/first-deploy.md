# First deploy to AWS, step by step (and how to tear it all down)

A walkthrough for a brand-new AWS account, from zero to a live API at `https://api-staging.hackerlab.network`
and `https://api.hackerlab.network`, plus how to remove everything again. `infra/README.md` is the reference
runbook (every deploy, changes, troubleshooting); ADR-040 explains why there are two environments.

## The big picture

Three parts, in three places:

| Part | Where | Who sets it up |
|---|---|---|
| Backend: the API and the workers | AWS (Singapore, `ap-southeast-1`) | the scripts in this repo do most of it |
| Database and sign-in | Supabase, one project per environment | you, in its dashboard |
| Website | Vercel | you, in its dashboard |

The domain stays in Cloudflare; nothing moves. Terraform adds the two DNS records it needs by itself
(`api-staging.hackerlab.network` and `api.hackerlab.network`): you only give it a Cloudflare key (step 7).

You set up two environments: **staging** (the rehearsal, branch `dev`) first, then **production** (the real show,
branch `main`). Production only ships code that already ran healthily on staging, so the order matters.

Cost: about $55–65 a month per environment at rest, so $110–130 for both. Remove everything with
[Tear it all down](#tear-it-all-down) when you no longer need it.

---

## Part 1: Make the AWS account safe (~10 min, once)

1. **Protect the root login.** Sign in at console.aws.amazon.com → your name (top right) → **Security
   credentials** → **Assign MFA device** → authenticator app, scan the QR code. From now on use root only for
   billing.
2. **Set a spending alarm.** Search **Budgets** → **Create budget** → **Monthly cost budget** → $150 with your
   email. Also look at **Billing → Credits**: new accounts often get free credits.
3. **Pick Singapore** (`ap-southeast-1`) in the region menu at the top right: the same region as Supabase and
   Upstash, so calls stay fast. Everything below lives there.

## Part 2: Give your laptop a key to AWS (~5 min, once)

4. **A user just for deploys.** Search **IAM** → **Users** → **Create user** → name `agentspace-deploy` → **Attach
   policies directly** → tick **AdministratorAccess** → **Create**.
5. **Its access key.** Open the user → **Security credentials** → **Create access key** → **Command Line Interface
   (CLI)** → tick the box → **Create**. Copy both values now; the secret is shown only once.
6. **Save it on your laptop:**

   ```sh
   aws configure --profile agentspace
   #   AWS Access Key ID:      (paste)
   #   AWS Secret Access Key:  (paste)
   #   Default region name:    ap-southeast-1
   #   Default output format:  json
   aws sts get-caller-identity --profile agentspace   # prints your account number: it works
   ```

   Tools you need: `aws`, `terraform` (`brew install hashicorp/tap/terraform`), `jq`, and Docker Desktop running.

## Part 3: Give Terraform a key to Cloudflare (~3 min, once)

7. In Cloudflare: **My Profile → API Tokens → Create Token → "Edit zone DNS"** template → **Zone Resources**:
   Include → Specific zone → `hackerlab.network` → **Create**. Copy the token. Don't save it in a file: you paste it
   into your terminal each session (step 12).

## Part 4: Staging's own database and Redis (~15 min)

Staging gets its own copies, so a rehearsal can never touch real users.

8. **Supabase:** **New project** → name `agentspace-staging`, region **Singapore**, save the database password.
   Then:
   - **Project URL** (Project Settings → API, like `https://abcd1234.supabase.co`): it goes in
     `infra/terraform/env/staging.tfvars` as `supabase_url` (already done: `ytgxjazvpjosmcuqtkat`).
   - **Session pooler URL** (**Connect** → Session pooler, port 5432; not the direct connection, Fargate has no
     IPv6). Change its start from `postgresql://` to `postgresql+asyncpg://`. You paste it in step 16.
   - **Auth → Providers:** turn on the same sign-in methods production has.
9. **Upstash:** **Create database** → name `agentspace-staging`, the **same region as production's**. Keep its
   `rediss://default:…@….upstash.io:6379` URL for step 16.
10. **The Supabase URL must be committed on `dev`** before deploying: the deploy script refuses a checkout with
    uncommitted changes. Change it with a PR into `dev`, never only locally.

## Part 5: Build staging on AWS (~30 min, mostly waiting)

11. **Use your main checkout, up to date.** Run everything from `~/Desktop/oss/agentspace` on `dev`, with Docker
    Desktop open:

    ```sh
    cd ~/Desktop/oss/agentspace
    git switch dev && git pull
    ```

12. **Set up this terminal:**

    ```sh
    export AWS_PROFILE=agentspace
    export CLOUDFLARE_API_TOKEN=paste-the-token-here
    export ENV=staging
    ```

13. **The shared pieces and Terraform's setup:**

    ```sh
    infra/terraform/bootstrap.sh
    ```

    Once per account it makes the S3 bucket for Terraform's state and the image repository (`agentspace-api`).
    Then it runs `terraform init` for staging. It ends with "Next: … tf.sh plan".

14. **Preview what Terraform will build:**

    ```sh
    infra/terraform/tf.sh plan
    ```

    Read the last line: about **30 to add, 0 to change, 0 to destroy**. Always run Terraform through `tf.sh`, never
    bare `terraform`: it keeps each environment on its own state file.

15. **Build it:**

    ```sh
    infra/terraform/tf.sh apply
    ```

    Type `yes`. About 5–10 minutes; the HTTPS certificate is the slow part. Terraform also adds the Cloudflare
    records. Deploy (step 17) right after: until then the worker tasks fail to start (no image yet) and the alarm
    fires, which is harmless.

16. **Fill in the secrets:**

    ```sh
    infra/scripts/set-secrets.sh
    ```

    It asks for the database URL (step 8) and the Redis URL (step 9), with hidden input, and generates the
    encryption key. **Never delete or replace `agentspace-<env>/AGENTSPACE_SECRET_KEY`**: it encrypts users' saved
    provider keys, and a new one makes them all unreadable.

17. **Ship the code:**

    ```sh
    infra/scripts/deploy.sh
    ```

    It builds the image, runs the migrations, starts the workers, then the API: about 5–10 minutes. At the end it
    marks the image "staged", which production needs later.

18. **Check it:**

    ```sh
    curl https://api-staging.hackerlab.network/health
    ```

    An answer means staging is live. No answer yet: DNS can take a minute or two, try again.

## Part 6: The website on Vercel (~10 min)

19. Vercel → your project (root directory `apps/web`) → **Settings → Environment Variables**. Each variable gets a
    **Production** value and a **Preview** value:

    | Variable | Production | Preview |
    |---|---|---|
    | `API_URL` | `https://api.hackerlab.network` | `https://api-staging.hackerlab.network` |
    | `NEXT_PUBLIC_SUPABASE_URL` | production's project | staging's project |
    | `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` | production's project | staging's project |

    Previews point at staging, so no preview ever reaches production's data.

20. **Staging Supabase → Auth → URL Configuration:** set the Site URL to the staging web URL, and add the Vercel
    preview URLs (`https://*-<team>.vercel.app/**`) and `http://localhost:3000/**` to the redirect URLs.

21. Open the Vercel preview of `dev`, sign in, and send a long message: check it streams to the end.

## Part 7: Production (after staging works)

22. **Create the `main` branch from `dev`** and protect it in GitHub (Settings → Branches), like `dev`:

    ```sh
    git push origin origin/dev:refs/heads/main
    ```

    In Vercel, **Settings → Git → Production Branch** = `main`.

23. **A folder for releases**, so your main checkout stays on `dev`:

    ```sh
    git worktree add ~/Desktop/oss/agentspace-release main
    cd ~/Desktop/oss/agentspace-release
    ```

24. **Steps 12–18 again with `export ENV=prod`**, in the release folder. In `set-secrets.sh` paste **production's**
    Supabase session pooler URL and Upstash URL. Check `https://api.hackerlab.network/health` at the end.

    The production deploy never builds: it reuses the image staging ran. "never ran on staging" means that code
    hasn't been deployed to staging yet: deploy `dev` to staging first.

25. **Production Supabase → Auth → URL Configuration:** add the production web URL to the redirect URLs.

## Every release after that

```sh
# 1. PRs merge into dev as usual. Then, in ~/Desktop/oss/agentspace:
git switch dev && git pull && ENV=staging infra/scripts/deploy.sh
# 2. Try it on staging (the Vercel preview of dev).
# 3. Release PR dev → main, then merge it:
gh pr create --base main --head dev --title "Release: <what>"
# 4. In ~/Desktop/oss/agentspace-release:
git pull && ENV=prod infra/scripts/deploy.sh
```

## If something goes wrong during setup

| What you see | What to do |
|---|---|
| `AWS profile 'agentspace' doesn't work` | Redo step 6. Check `aws sts get-caller-identity --profile agentspace` |
| `set ENV=staging or ENV=prod` | Step 12: `export ENV=staging` in this terminal |
| `isn't set up on this machine yet` | Run `infra/terraform/bootstrap.sh` (step 13) with the same `ENV` |
| `plan` complains about `supabase_url` | Step 10: the Supabase URL isn't in `env/<env>.tfvars` on this checkout |
| "This AWS account currently does not support creating load balancers" | New accounts are sometimes blocked. **AWS Support → Create case** (account and billing, free): ask to enable Elastic Load Balancing, then run `apply` again |
| `apply` waits on the certificate for over 15 min | The Cloudflare token must be for `hackerlab.network` with DNS edit rights (step 7) |
| `uncommitted changes would be deployed untraceably` | Commit through a PR, or remove the changes, then deploy again |
| `isn't on origin/dev` / `isn't on origin/main` | You're on a commit that isn't merged. `git switch dev && git pull` (or `main` in the release folder) |
| Migration failed | The deploy stopped before any new code ran. Read the printed log; usually the database URL in the secret is wrong (`set-secrets.sh AGENTSPACE_DATABASE_URL`) |
| `/health` doesn't answer | Wait two minutes for DNS. Then `aws logs tail /ecs/agentspace-$ENV-api --since 15m` |

---

## Tear it all down

Removes the AWS resources so they stop costing money. Do it one environment at a time with the same terminal setup
as step 12 (`AWS_PROFILE`, `CLOUDFLARE_API_TOKEN`, and `ENV`).

**It can't be undone.** Users' saved provider keys become unreadable if the secret key is deleted. The Supabase
and Upstash data is not touched by any of this: it lives outside AWS (last section).

### A. Destroy one environment (~10–15 min)

1. **Set the environment:**

   ```sh
   cd ~/Desktop/oss/agentspace
   export AWS_PROFILE=agentspace CLOUDFLARE_API_TOKEN=... ENV=staging   # or prod
   ```

2. **Let Terraform forget the secret key's box.** Its box has `prevent_destroy`, so `destroy` refuses to run while
   Terraform manages it. This keeps the key in AWS; you delete it on purpose in step 5.

   ```sh
   infra/terraform/tf.sh state rm aws_secretsmanager_secret.secret_key
   ```

3. **Let busy workers stop.** A worker that is running something protects itself from being stopped (ADR-038),
   which can make the next step wait up to an hour. Lift it first:

   ```sh
   TASKS="$(aws ecs list-tasks --cluster agentspace-$ENV --service-name agentspace-$ENV-worker --query taskArns --output text)"
   [ -n "$TASKS" ] && aws ecs update-task-protection --cluster agentspace-$ENV --tasks $TASKS --no-protection-enabled
   ```

   Any runs still going are cut off and show as interrupted.

4. **Destroy:**

   ```sh
   infra/terraform/tf.sh destroy
   ```

   Read the plan (about 30 to destroy, nothing to add), type `yes`. This removes the load balancer, certificate,
   Cloudflare records, services, cluster, roles, firewalls, log groups, alarm and the other secrets' boxes.

5. **Delete the secrets for good.** Secrets Manager keeps a deleted secret for 30 days, and during that time a
   new `apply` can't create one with the same name. Delete them right away instead. **The secret key is in this
   list: only do this if you're sure, or if the environment's database is going too.**

   ```sh
   for name in AGENTSPACE_SECRET_KEY AGENTSPACE_DATABASE_URL AGENTSPACE_REDIS_URL \
               LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY DAYTONA_API_KEY; do
     aws secretsmanager delete-secret --secret-id "agentspace-$ENV/$name" \
       --force-delete-without-recovery >/dev/null 2>&1 && echo "deleted: agentspace-$ENV/$name"
   done
   ```

   To keep the secret key for later instead, leave `AGENTSPACE_SECRET_KEY` out of the list (see "Coming back
   later").

6. **Clean up old task definitions** (free, but tidy):

   ```sh
   for family in agentspace-$ENV-api agentspace-$ENV-worker; do
     for arn in $(aws ecs list-task-definitions --family-prefix "$family" --query taskDefinitionArns --output text); do
       aws ecs deregister-task-definition --task-definition "$arn" >/dev/null && echo "deregistered: $arn"
     done
   done
   ```

7. **Forget the local Terraform folder:** `rm -rf infra/terraform/.terraform-$ENV`.

Repeat with `ENV=prod` (or `ENV=staging`) for the other environment.

### B. Remove the shared pieces (after both environments are gone)

The image repository and the state bucket serve both environments, so they go last.

```sh
# Every image, then the repository.
aws ecr delete-repository --repository-name agentspace-api --force

# The state bucket is versioned: delete every version of every file, then the bucket.
BUCKET="agentspace-tfstate-$(aws sts get-caller-identity --query Account --output text)"
aws s3api list-object-versions --bucket "$BUCKET" --output json |
  jq '{Objects: [((.Versions // []) + (.DeleteMarkers // []))[] | {Key, VersionId}], Quiet: true}' > /tmp/state-versions.json
jq -e '.Objects | length > 0' /tmp/state-versions.json >/dev/null &&
  aws s3api delete-objects --bucket "$BUCKET" --delete file:///tmp/state-versions.json
aws s3api delete-bucket --bucket "$BUCKET" && echo "deleted: s3://$BUCKET"
rm /tmp/state-versions.json
```

### C. Check nothing is left

```sh
# Anything still tagged as ours (empty list = clean). Deleted things can linger here for a few minutes.
aws resourcegroupstaggingapi get-resources --tag-filters Key=app,Values=agentspace \
  --query 'ResourceTagMappingList[].ResourceARN'
```

The next day, look at **Billing → Bills** (or Cost Explorer): the daily cost should drop to zero.

### D. Outside AWS (only if you want them gone too)

- **Supabase:** Project Settings → General → **Delete project**. This deletes the database and every user.
- **Upstash:** the database → Settings → **Delete**.
- **Vercel:** remove the `API_URL` and `NEXT_PUBLIC_SUPABASE_*` variables, or delete the project.
- **Cloudflare:** Terraform already removed its DNS records; delete the API token under My Profile → API Tokens.
- **AWS key:** IAM → Users → `agentspace-deploy` → delete its access key (or the user). On your laptop, remove the
  `[agentspace]` entries from `~/.aws/credentials` and `~/.aws/config`.
- **AWS account itself:** Account → **Close account**, only if you won't use it again.

### Coming back later

- **Fresh start:** follow this guide from Part 5 again: `bootstrap.sh`, `plan`, `apply`, `set-secrets.sh`,
  `deploy.sh`. A new secret key is generated, so users must add their provider keys again.
- **Kept the secret key** (left it out in step A5): `apply` stops with "already exists". Hand the box back to
  Terraform first, then apply:

  ```sh
  infra/terraform/tf.sh import aws_secretsmanager_secret.secret_key \
    "$(aws secretsmanager describe-secret --secret-id agentspace-$ENV/AGENTSPACE_SECRET_KEY --query ARN --output text)"
  ```

- **`apply` says a secret is "scheduled for deletion":** step A5 was skipped. Run it now (or
  `aws secretsmanager restore-secret --secret-id agentspace-$ENV/<NAME>` to bring the old one back), then apply.
