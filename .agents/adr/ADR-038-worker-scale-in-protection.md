# ADR-038 — Workers on their own ECS service, protected from scale-in while they drive runs

- **Status:** Accepted; §3 superseded in part by ADR-082 (the API reports its open streams, which scale it)
- **Date:** 2026-12-10
- **Deciders:** project owner

## Context
ADR-037 change 2: the worker becomes its own ECS service (`agentspace-worker`, same image, another command), the
API stops taking runs (`AGENTSPACE_EMBEDDED_WORKER=false`), and workers scale on the run queue.

Scaling *in* is the new risk. When the queue empties, ECS stops a worker task: `SIGTERM`, then `SIGKILL` after
`stopTimeout`, at most **120 s on Fargate**. Our drain (ADR-030 §3) lets runs go on for 100 s and marks the rest
`interrupted`. Agent runs often take longer than that, and scale-in happens every quiet spell, so without more,
autoscaling would cut runs off far more often than deploys do.

The owner's prediction: "some event or check where AWS asks the worker whether it's safe to remove". AWS has
the reverse: **ECS task scale-in protection**. The task itself says "protected" (with an expiry) through the ECS
agent (`PUT $ECS_AGENT_URI/task-protection/v1/state`), and scale-in and deployments skip protected tasks until it
is lifted or expires (1 min to 48 h, default 2 h).

How the reference designs do it:

- **CompanyOS** runs its worker as an ECS service with the API's image (`infra/terraform/modules/ecs-api`) and the
  same `stop_timeout` (120 s), and drains on `SIGTERM` (`apps/api/src/shared/drain.ts`). It doesn't use task
  protection: its jobs are short and at least once, so a cut job runs again.
- **opencode** and **pi** run on one machine; nothing scales in.

## Decision

### 1. A busy worker protects itself (`agentspace/scale_in.py`)
`ScaleInGuard` keeps the task's protection matching "does this worker drive any run?":

- right after it takes a run, it turns protection on, for **60 min**;
- every **15 s** a loop checks: still busy and 15 min since the last call → renew; idle → lift;
- it sends only changes and renewals, one at a time (a lock), and re-reads "busy?" inside the lock, so a lift
  racing a new run can't land last;
- a failed call (throttled, no permission) is logged and retried on the next check; it never stops the worker.

The flag expires by itself, so a hung worker can't block scale-in or deploys for more than an hour. It's on only
with `AGENTSPACE_WORKER_SCALE_IN_PROTECTION=true`, which fails at start outside ECS (no `ECS_AGENT_URI`), rather
than never protecting anything without a word.

Protection only stops scale-in and deployments. A crash, an out-of-memory kill or a manual stop still goes through
the drain and the heartbeat sweep (ADR-029), as before.

### 2. Deploys lift it on purpose
ECS deployments wait for protected tasks too, and an old worker on a busy queue keeps taking new runs, so a deploy
could wait an hour. `deploy.sh` rolls the workers first; once the new tasks run, it lifts protection on the old
ones (`aws ecs update-task-protection --no-protection-enabled`), every 15 s until they're gone in case one
re-protected itself. Old workers then drain like the API: runs get 100 s, the rest are marked `interrupted`. A
deploy cuts runs the way it does today; scale-in doesn't. Step 54 (durable runs) is what makes a deploy harmless.

### 3. The service (`infra/terraform/workers.tf`)
- No load balancer and an outbound-only security group: workers serve no HTTP.
- A task role allowed only `ecs:UpdateTaskProtection` / `ecs:GetTaskProtection` on this cluster's tasks.
- Target tracking on `100 × (max QueuedRuns + sum RunsInFlight) / sum WorkerSlots`, target **70 %**: a worker is
  added before every slot is full. Scale out after 60 s, in after 300 s. 1 to 4 tasks (`workers_min`,
  `workers_max`); at least 1, because the workers are what report the queue.
- Alarm `agentspace-runs-waiting`: `OldestQueuedSeconds` over 60 s for 3 minutes, with missing data counted as
  breaching, so "no worker reports at all" pages too. To SNS `agentspace-alerts`, emailed when `alert_email` is set.
- The API's task definition gets `AGENTSPACE_EMBEDDED_WORKER=false` and no longer reports metrics.

## Alternatives considered
- **Drain only (CompanyOS).** Nothing to build, but every scale-in cuts runs older than 100 s.
- **A longer `stopTimeout`.** Fargate's maximum is 120 s.
- **Never scale in.** Safe, but we pay for the busiest hour all day.
- **Let deploys wait for protection.** No run is cut by a deploy, but a deploy can take an hour, and old workers
  keep taking new runs on old code. A "retire" signal (stop taking, finish, then leave) would fix that; it needs a
  way to tell old workers from new ones that survives a rolled-back deploy. Revisit if deploys cutting runs hurts
  before step 54 lands.
- **Protect at start, before taking.** Closes the gap between taking a run and protecting (a few ms), but an idle
  worker would hold protection too, and scale-in would never find a worker to remove.

## Consequences
- A worker can still be picked in the few milliseconds between lifting its protection and taking a new run; that
  run then gets the drain, as every run does today.
- `deploy.sh` now has six steps and rolls two services; a first deploy after this change starts the first worker.
- Before the first deploy after `terraform apply`, worker tasks fail to start (the image tag doesn't exist yet).
  Harmless: the running API still takes runs itself until it is deployed with the new settings.
- More to pay for: one more 0.5 vCPU task at least (~$12 a month), up to four under load.
- `shortcut:` none. The metric adds sums over one-minute periods, so a worker that reports twice in a period
  counts twice in both the top and the bottom of the ratio; close enough for a 70 % target.
