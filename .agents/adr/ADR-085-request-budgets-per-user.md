# ADR-085 — Request budgets per user: a token bucket in Redis, a 429 the web app counts down

- **Status:** Accepted; §4 superseded in part by ADR-087 (a request Redis can't count goes on each server's own count
  in memory, every budget included, instead of going uncounted; only Redis failing, never a wait for a connection,
  stops the limiter asking Redis for 5 s)
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #11; the defaults and the measurements behind them are recorded here;
  supersedes in part ADR-026, its "no request rate limit")

## Context
The app caps what a user holds at once: 3 runs (ADR-026), 3 terminals (ADR-062), 20 schedules (ADR-046). Nothing
limited how often they ask. ADR-026 left request limits to "the deploy, where the load balancer can do them", but the
load balancer can't tell people apart: the browser calls `/api/*` on Vercel, which rewrites it to the ALB, so nearly
every request reaches the ALB from one of Vercel's addresses.

One person's script, or a runaway client, slows everyone down. Measured with a new load-test scenario, `flood` (10
people use the app as in `steady` for 30 s while one more user's script asks for its chat 500 times a second, at most
64 at once; one API server and one worker on a laptop): the API answered the script 278 times a second, every one, at
101% CPU (67% on average), and the people's requests took 191-244 ms at the median and 379-603 ms at p95 (a prompt's
start: 603 ms), where `steady`, without the script, sees 6-20 ms and 13-34 ms.

What a request costs depends on its route. Most read or write the app's own rows (a database connection for a few
milliseconds); some reach the user's sandbox or another service with their keys (a Daytona call held for seconds, a
file read from it, an MCP or Composio sign-in); some start a model run (rows, Redis, a worker slot, the user's model
money).

## Decision
**In one line:** every signed-in request spends a token from one of its user's three budgets, counted in Redis by one
script call; past it, a 429 with `Retry-After` and a body the web app counts down; a Redis that can't count lets
requests through.

### 1. Three budgets, by what a route costs
| Budget | Routes | Default | Sized from |
|---|---|---|---|
| `runs` | send, continue, compact, steer, follow-up, an approval's answer, a branch, a playbook and its resume, an undo, an agent draft (a model call), the test page's stream | 60 a minute, 30 at once | A person sends a few a minute; answering a run's questions one after another sends 10 or so at once. `max_runs_per_user` still caps runs at once. |
| `sandbox` | the files panel (folders, search, a file, a turn's diff), waking the workspace, previews and their links, a terminal's ticket, an MCP server's test, sign-in and sign-out, Composio's apps, connect and disconnect, saving a key (checked with its provider), an export, an output's download | 300 a minute, 150 at once | The files panel asks again for each open folder and file whenever a tool writes, and previews every 3 s: about 120 a minute while an agent writes a file a second with the panel open. An `@` search sends one each time typing pauses. |
| `cheap` | everything else, Stop and a task's Stop included | 600 a minute, 300 at once | A busy person sends about 150 a minute (three tabs, each polling a running chat's status every 3 s and its running tasks every 2 s); opening a chat sends 10-60 at once (the chat, a page of messages and their pictures, undo points, tasks), and a browser bringing back five tabs, five of those. |

Settings `AGENTSPACE_RATE_LIMIT_CHEAP`, `_SANDBOX` and `_RUNS`, each JSON (`{"per_minute": 600, "burst": 300}`), and
`AGENTSPACE_ENABLE_RATE_LIMITS` (on) to turn them all off.

A route spends `cheap` unless its function is marked `@spends("runs")` or `@spends("sandbox")` (`api/deps.py`). One
dependency, `rate_limited`, sits in `signed_in` beside `require_user` (`main.py`). It reads the matched route's
function from the request scope, which the router fills before any dependency runs, and it runs before the route's own
dependencies, so a refused request has taken no database connection, saved nothing and queued nothing. Every router
included with a sign-in counts, and a new route is `cheap` until marked. A stream (a run's SSE, a reattach, a
terminal's socket through its ticket) counts once, when it opens. A test asks every route in the OpenAPI schema with
every budget spent and expects a 429 from each, naming the budget it spends.

### 2. A token bucket per user and budget, kept as one number (GCRA)
Each user's bucket for a budget is one Redis key, `<prefix>rate:<budget>:<user id>`, holding the moment the bucket
will be full again (GCRA, the generic cell rate algorithm: a token bucket stored as a timestamp). One Lua script
(`rate_limits.py`) reads it, decides and writes it, atomically, in one round trip (`EVALSHA`, loaded again by
redis-py if Redis forgot it). A refusal writes nothing; the key expires once the bucket is full again, so an idle user
costs no memory. Times are whole milliseconds from the API server's clock, passed in, as `@upstash/ratelimit` does
(Fargate keeps tasks' clocks in sync; a skew of a few milliseconds moves a limit by as much).

A token bucket, not a sliding window: people's traffic comes in bursts (opening a chat), which a bucket lets through
whole and then holds to a steady rate. A refused request waits for one token (a second at most at these rates), not
for a window to slide past, and `Retry-After` says when, rounded up to a second. A sliding log would keep a sorted set
of every request.

On Upstash, the script starts with `#!lua flags=allow-key-locking`: without it a script holds one lock over the whole
database, so every request's script would wait for every other's. Redis itself refuses the flag ("Unexpected flag in
script shebang"), so it is added only for a `*.upstash.io` URL.

### 3. By user, never by address; the routes that work before a sign-in
Signed-in requests count by the user id in their verified token. No address can be trusted to tell people apart.
Browsers reach the ALB through Vercel, and nothing tells Vercel's requests from anyone else's: the ALB is open to the
internet (terminal sockets connect to it directly) and Vercel signs nothing, so any caller can send an
`X-Forwarded-For` of its choosing, and uvicorn trusts every forwarded header (`--forwarded-allow-ips *`), so the
client address it reports is whatever the caller wrote first. The only address nobody can forge is the one the ALB
appends, and for every request through Vercel that is Vercel's.

So the routes that work before a sign-in have no limit here, and each is bounded otherwise: `/health` (the load
balancer's check every 15 s, a constant answer); the MCP sign-in callback (real work only for a pending sign-in that a
signed-in user started, used once; a made-up one is one delete by primary key); the terminal socket (it needs a
one-use ticket that `POST .../terminal` minted under the `sandbox` budget; a malformed ticket is refused before Redis
is asked, and a well-formed one is one `GETDEL`). A request without a valid token is refused by the sign-in check
before anything is counted.

### 4. Redis trouble lets requests through
Every budget fails open: a request Redis can't count within 0.2 s goes ahead uncounted, and so do the next 5 s of
requests on that server, without asking Redis; one warning says so. Healthy, a script call takes about a millisecond
here and a few from Upstash in the region (ADR-030), so the limiter never makes a request slow.
- `cheap`: these routes work without Redis; refusing them would turn a Redis outage into the whole app's.
- `sandbox`: the user's own Daytona and Composio keys pay, and those services limit their own callers.
- `runs`: queueing a run needs Redis anyway, so in an outage runs fail on their own; when Redis is only slow, the
  3 runs at once still hold (Postgres), and the model money is the user's own.

### 5. The answer
`429` with `Retry-After` in whole seconds, rounded up, at least 1, and the body `{"detail": {"code": "rate_limited",
"message": "Too many requests: try again in 12 s.", "retry_after": 12, "budget": "runs"}}`. The run cap's own 429
keeps its code, `too_many_runs`: waiting doesn't end it, stopping a run does. Each server logs refusals at most once a
minute: how many, by budget, from how many users, and the user with the most.

### 6. The web app counts down
- The API client (`lib/api/client.ts`) throws a `RateLimitedError` (`lib/api/rate-limit.ts`) for a rate-limit 429,
  as it throws for a network failure, which every caller already handles, and a notice (`RateLimitNotice`, on every
  page) counts down "Too many requests: try again in N s", then says "You can try again now" and leaves. It sits over
  the sidebar's foot, no wider than the sidebar: bottom right, it covered the composer's Send button in a 1536 px
  window, and top right, a card's buttons. An error shown where an action failed says "Too many requests: wait a few
  seconds, then try again.": it stays as it was, so a count there would go stale.
- A run the chat starts (send, Continue, Compact, a playbook, an undo) is refused on its SSE request: the chat says so
  in place, counting down, instead of the notice, and the composer keeps what was typed. A steered message goes back to
  the message box. A stream that follows a run (a reload, a reconnect) waits out the refusal and opens again.
- TanStack Query retries a refused query once its budget is back, never sooner (`retryDelay`), and the polls (chat
  status, tasks, schedules, previews) stretch their interval while their last answer was a refusal.

## Alternatives considered
- **A per-IP rate rule in AWS WAF on the ALB** (ADR-026's plan): rejected. Requests come from Vercel's addresses, so
  it would throttle everyone together, and it can't see users.
- **A safe edge backstop** (proposed, not built): Vercel adds a secret header to every `/api` request it forwards
  (a `vercel.json` transform, or the web app's proxy, setting it from an environment variable); one WAF rate rule
  counts requests carrying it by the forwarded visitor address (`FORWARDED_IP` on `X-Forwarded-For`, which Vercel
  overwrites), another counts requests without it by their source address (direct callers of the ALB). That stops a
  flood of unsigned or many-account traffic before the API, which per-user budgets can't; it costs a WAF ($5 a month,
  $1 a rule, $0.60 a million requests) and a secret to rotate in two places.
- **A fixed or sliding window counter** (`INCR` + `PEXPIRE`, one or two keys): as cheap, but a burst spends a
  window's allowance at once and then waits up to a whole window, and a fixed window lets twice the rate through
  around its edge.
- **A limiter in each server's memory** (CompanyOS's, replica-local): no Redis call, but each of N servers allows the
  full budget, N changes as the API scales (ADR-082), and the load balancer spreads a user over all of them.
- **A library** (slowapi, fastapi-limiter): keys by client address by default, adds a dependency for what here is one
  script and a class, and still needs a marker per route for the budgets.
- **A middleware instead of a dependency**: it runs before routing and before the sign-in check, so it would have to
  find the route and verify the token again itself; a dependency gets both from FastAPI, as the sign-in check does
  (ADR-024).
- **Failing closed for `runs`**: an outage already refuses runs (they need Redis), and a slow Redis would refuse
  every person's prompt while the run cap keeps holding.

## Consequences
- `flood` after the change, the same sizes: the script asked 444 times a second (refusals are quick); 599 were
  answered (the burst of 300, then 10 a second) and 12,710 refused with 429. The API used 23% CPU on average, down
  from 67%, and the people's median went back to 5-18 ms (from 191-244 ms); their p95 is 34-135 ms (from 379-603 ms):
  the API's CPU was pegged only for the first 1.3 s, while the script's burst of 300 went through, and held at
  12-46% (28% on average) for the rest. At 200 a second, which one server still answers, the API's average CPU went
  from 50% to 21%.
- `steady` (20 people for 60 s): no request refused; the median moved by 1-2 ms and p95 by 1-7 ms; Redis counted 165
  commands per agent run instead of 117 (each request adds 3: the `EVALSHA` and its `GET` and `SET`).
- A refused request still costs the sign-in check and one Redis call: in `flood`, a quarter or less of an answered
  read's CPU. A flood from many accounts, or without a token, needs the edge (Vercel's DDoS protection in front of
  `/api`, the backstop above for direct callers).
- Upstash: one script call per request, billed as 2-3 commands on a per-command plan. Production's Fixed plan isn't
  billed per command (ADR-030 §6); on the free tier (500K a month), a tab left in view all month adds about 260K (its
  status poll every 30 s), so a staging database there wants `AGENTSPACE_ENABLE_RATE_LIMITS=false` or a paid plan.
- A token naming an unknown signing key makes the verifier fetch Supabase's keys again on every such request
  (`auth.py`), before any budget can count it: an unauthenticated amplification left for later.
- A new route is `cheap` until someone marks it; one that starts runs or reaches a sandbox wants `@spends`.
