"""App settings, read from the environment."""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from agentspace.rate_limits import BudgetName, RateBudget
from agentspace.tools import ToolSetName


# TS: like parsing process.env with a zod schema (e.g. t3-env): fields are filled from env vars and validated.
class Settings(BaseSettings):
    """Read from environment variables (prefix `AGENTSPACE_`) and `apps/api/.env`."""

    model_config = SettingsConfigDict(env_prefix="AGENTSPACE_", env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    """Holds each session's workspace folder, the skills and the generated secret key."""
    database_url: str = "postgresql+asyncpg://postgres:postgres@127.0.0.1:55322/postgres"
    """A Postgres URL (ADR-027). The default is the shared dev database, `postgres` on the local Supabase that
    `pnpm dev:api` starts; a worktree that ran `pnpm db:own` sets its own in `.worktree.env`."""
    database_pool_size: int = Field(default=5, ge=1)
    """Connections kept open per process for requests and runs; up to as many more open when it's busy."""
    database_transaction_pooler_port: int | None = Field(default=None, ge=1, le=65_535)
    """Sends that pool to this port on `database_url`'s host: Supabase's transaction pooler (6543), which shares a
    few Postgres connections among every server (ADR-081). The heartbeat's connection and the migrations stay on
    `database_url`, the session pooler, where each client is a Postgres connection of its own. Unset: all on it."""
    database_connection_budget: int | None = Field(default=None, ge=1)
    """The most connections this process may open to `database_url`: its share of the session pooler's pool size,
    which Terraform works out (ADR-081). Startup fails if `database_connections` is more. Unset: not checked."""
    database_statement_timeout_ms: int = Field(default=25_000, ge=1)
    """The longest one SQL statement may run before Postgres cancels it."""
    redis_url: str = "redis://127.0.0.1:55379/0"
    """Redis for run events and stop/steer requests, shared by every API server (ADR-029). The default is the
    local one `pnpm dev:api` starts; production points at Upstash (`rediss://`, ADR-030)."""
    redis_prefix: str = "agentspace:"
    """Starts every Redis key, so tests (or two apps) can share one Redis without seeing each other's keys."""
    redis_max_connections: int = Field(default=3, ge=1)
    """Redis connections per process for commands; a burst waits for a free one. Reads that block add their own:
    one that every Stream the process follows shares, and one for a worker's doorbell (ADR-075)."""
    run_heartbeat_seconds: float = Field(default=5, gt=0)
    """How often a server checks in for its runs and tasks, and looks for ones whose server went silent."""
    run_stale_seconds: float = Field(default=90, gt=0)
    """How long a server may go without checking in for a run or task before it is marked interrupted, once Redis
    has stopped hearing from that server too (ADR-079); also how long the server's word in Redis lasts.

    A false "dead" ends real work; a late one only frees a dead server's chats later. So this is far above how far
    apart a healthy server's check-ins get. They come every 5 s (`run_heartbeat_seconds`), and one that fails gives
    up within 5 s waiting for the heartbeat's connection + 5 s for its ping (ADR-093) + 5 s opening a new one + 5 s
    for its update (`HEARTBEAT_*` in `session/db.py`), the next coming 5 s later: once a frozen database answers
    again, a check-in lands within 25 s. After a 40 s freeze (scaling to-do #7) that is 5 + 40 + 25 = 70 s since the
    last one at most, 20 s short of this.
    """
    shutdown_grace_seconds: float = Field(default=0, ge=0)
    """On shutdown (a deploy's SIGTERM), how long running runs may go on to finish before the rest are interrupted.
    0 locally, so a reload is instant; production sets it below ECS's `stopTimeout` (ADR-030)."""
    embedded_worker: bool = True
    """Run a worker inside the API process, so one command runs everything (ADR-037). Off on an API service
    whose runs are taken by separate `agentspace-worker` processes."""
    worker_concurrency: int = Field(default=8, ge=1)
    """Runs one worker drives at once; a run mostly waits on the model, so one process holds several."""
    worker_background_share: float = Field(default=0.5, gt=0, le=1)
    """The share of a worker's slots background runs (schedules, background results) may hold at once, rounded down
    but at least one; the rest wait for people's runs (ADR-084). 1 lets background runs fill every slot."""
    worker_poll_seconds: float = Field(default=30, gt=0, le=30)
    """How long an idle worker waits for the doorbell before it looks at the queue anyway, in case a ring was lost
    (ADR-088). Every queued run rings, so this only bounds a lost ring's wait; long, since each look costs a Redis
    command and a query. At most 30: the blocking Redis client's 40 s read timeout must outlast the wait."""
    worker_metrics: Literal["off", "cloudwatch"] = "off"
    """`cloudwatch`: every worker logs the queue depth for autoscaling (ADR-037 §10), every API server its open
    streams (ADR-082), and every server the runs its sweeps end (ADR-079) and its file store's failed calls (ADR-086),
    as CloudWatch Embedded Metric Format lines. Off by default, so a dev terminal isn't filled with them."""
    worker_metrics_seconds: float = Field(default=60, gt=0)
    """How often a worker reports the queue depth, and an API server its open streams, when `worker_metrics` is on."""
    worker_metrics_namespace: str = "agentspace"
    """The CloudWatch namespace the metrics go to. One per environment (`agentspace-staging`, ADR-040), so
    staging's queue never scales production's workers."""
    worker_scale_in_protection: bool = False
    """Protect this ECS task from scale-in while its worker drives runs (ADR-038). Only in an ECS task: it needs
    the `ECS_AGENT_URI` ECS sets, and a task role allowed `ecs:UpdateTaskProtection`."""

    default_provider: str = "openrouter"
    default_model: str = "anthropic/claude-sonnet-5.5"
    favorite_models: list[str] = []
    """Model ids the picker lists first, if it offers them (ADR-071). Set as JSON:
    `AGENTSPACE_FAVORITE_MODELS='["a/b", "c/d"]'`."""
    default_system_prompt: str = (
        "You are agentspace's agent, a general-purpose AI agent. You get real work done for the user in their "
        "workspace: reading and changing files, running commands, and using the tools listed below."
    )
    """The preamble of a new session's system prompt; tool, rules and workspace sections are added on each run."""
    skills_dir: Path | None = None
    """Skill folders (each with a `SKILL.md`) shared by every session, read-only to the model (ADR-016).
    Defaults to `skills` in `data_dir`."""
    max_turns: int = 50
    approval_timeout_seconds: float = Field(default=600, gt=0)
    """How long a tool call waits for the user to allow it before it is denied (ADR-039)."""
    subagent_max_turns: int = Field(default=20, ge=1)
    """Turns a subagent may take before it stops, in place of `max_turns` (ADR-052)."""
    subagent_timeout_seconds: float = Field(default=900, gt=0)
    """How long a subagent may run, approvals waited for included, before it is stopped (ADR-052)."""
    max_tasks_per_session: int = Field(default=4, ge=1)
    """Background tasks one session may have running at once (ADR-055)."""
    max_tasks_per_user: int = Field(default=8, ge=1)
    """Background tasks one user may have running at once, over all their sessions (ADR-055)."""
    task_timeout_seconds: float = Field(default=1800, gt=0)
    """The longest a background command may run before it is stopped (ADR-055)."""
    task_output_max_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    """A background command whose output passes this is stopped, so it can't fill the disk (ADR-055)."""
    task_delivery_wait_seconds: float = Field(default=3600, gt=0)
    """How long a finished task waits for a busy session to free up to start its run; after that its result
    goes in with the session's next run (ADR-055)."""
    tool_search_threshold_tokens: int = Field(default=10_000, ge=0)
    """Above this many tokens of MCP tool definitions in a run, MCP tools are offered on demand through
    `tool_search` instead of on every call (ADR-048). 0 defers them whenever there are any."""
    auto_retry_max_attempts: int = Field(default=4, ge=1)
    """Tries per model call when it fails for a passing reason (rate limit, 5xx, dropped connection; ADR-049).
    1 turns auto-retry off."""
    max_output_tokens: int = 8192
    """Per model reply. Sent as `max_tokens`; raise it for long file writes."""
    prompt_caching: bool = True
    """Mark cache breakpoints for models that cache only where told, such as Claude (ADR-053). Off still counts
    the tokens models like GPT and DeepSeek cache by themselves; that caching can't be turned off from here."""
    memory_enabled: bool = True
    """Long-term memory (ADR-065): runs read the user's memories and get the `memory` tool; the reflector curates."""
    memory_prompt_tokens: int = Field(default=1_200, ge=100)
    """The hard cap on what memories add to a run's system prompt."""
    memory_reflector_enabled: bool = True
    """Run the reflector in every worker; it rereads recent chats and curates memories with the user's own key."""
    memory_reflector_model: str = "anthropic/claude-haiku-5.5"
    """A cheap OpenRouter model for the reflector (Haiku: $0.10 / $0.50 per million tokens); one call per pass."""
    memory_reflector_tick_seconds: float = Field(default=300, gt=0)
    """How often each worker's reflector looks for users with chats to reread."""
    memory_reflector_quiet_minutes: float = Field(default=10, ge=0)
    """A chat is reread once it has been quiet this long, so a pass never reads a conversation mid-way."""
    memory_reflector_interval_minutes: float = Field(default=60, ge=0)
    """Least time between two passes for one user."""
    memory_reflector_daily_passes: int = Field(default=6, ge=1)
    """Most passes per user per day, failed ones included: the cost cap on their key."""
    compaction_enabled: bool = True
    """Summarize the older part of a session when its context nears the model's window (ADR-009)."""
    compaction_reserve_tokens: int = 16384
    """Compact once the context is within this many tokens of the window, leaving room for the next reply."""
    compaction_keep_recent_tokens: int = 20000
    """About how many tokens of the newest messages compaction keeps as they are."""
    default_tool_set: ToolSetName = "all"
    """Tool preset for sessions created without one: `all`, `coding` or `read_only`."""
    enable_bash: bool = False
    """Give sessions the `bash` tool with the local backend. Off by default: commands run unsandboxed as the API's
    user (ADR-003). Sandboxed sessions always have it (ADR-035)."""
    enable_web_tools: bool = False
    """Give sessions `web_fetch` and `web_search` (ADR-045), with either backend: the fetch leaves from this server,
    behind the private-address guard. Off by default, since the model then reaches the internet."""

    workspace_backend: Literal["local", "docker", "daytona"] = "local"
    """Where sessions' files and commands live: a folder on this server, a Daytona sandbox per session (ADR-035), or,
    for development, a Docker container per session made like Daytona's (ADR-106)."""
    daytona_api_key: str | None = Field(default=None, validation_alias="DAYTONA_API_KEY")
    """Local mode only: copied into the local user's saved keys at startup if they have none (ADR-072). With the
    `daytona` backend every user's sandboxes run on their own Daytona account, with the key they saved."""
    sandbox_prefix: str = "agentspace"
    """Starts every sandbox's name (`<prefix>-<session id>`), so dev and production sandboxes are told apart."""
    sandbox_exec_timeout_seconds: float = Field(default=600, gt=0)
    """The longest a sandboxed command may run when the model gives no timeout."""
    sandbox_memory_gib: int = Field(default=3, ge=1, le=8)
    """RAM of each new sandbox (ADR-104); one made earlier keeps its size. 3 fits a Next.js dev server with a browser,
    and three running sandboxes (`max_runs_per_user`) in the 10 GiB of Daytona's Tier 1. Daytona's most is 8."""
    sandbox_auto_stop_minutes: int = Field(default=15, ge=1)
    """A sandbox stops after this long without API calls; its files are kept."""
    sandbox_auto_archive_minutes: int = Field(default=1440, ge=1)
    """Daytona moves a stopped sandbox to cheaper storage after this long; it wakes a little slower."""
    sandbox_network: Literal["vendor_default", "allow_list", "blocked"] = "vendor_default"
    """A sandbox's outbound network (ADR-035). `vendor_default`: Daytona's own policy, which on its Tiers 1–2 is
    package registries, git hosts and model providers only (and can't be changed). `allow_list`: only
    `sandbox_allowed_domains` (Daytona Tier 3+, where the default is the whole internet). `blocked`: none."""
    sandbox_allowed_domains: list[str] = [
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "github.com",
        "codeload.github.com",
        "objects.githubusercontent.com",
        "raw.githubusercontent.com",
    ]
    """With `sandbox_network=allow_list`, the only sites a sandbox can reach. Set as JSON."""
    local_preview_origin: str = Field(default="http://localhost:8000", pattern=r"^https?://localhost(:\d{1,5})?$")
    """With the `local` backend, where the browser reaches this API; each app preview is served on its own origin
    under it, `http://<signed label>.localhost:<port>` (ADR-061). `pnpm dev:api` sets it from `API_PORT`."""
    preview_link_seconds: int = Field(default=8 * 3600, ge=60, le=7 * 24 * 3600)
    """How long a preview link works (ADR-061). The link is the credential, so it is kept to about a work day; the
    preview pane asks for a new one when it reloads."""
    enable_mcp: bool = False
    """Start (or, for a URL, connect to) the saved MCP servers with the `local` backend. Off by default: a stdio one
    runs a command on the host (ADR-017). In a sandbox MCP is always on: stdio servers run in the user's own
    sandbox, and remote ones are called from this server behind the address guard (ADR-036)."""
    composio_api_key: str | None = Field(default=None, validation_alias="COMPOSIO_API_KEY")
    """A Composio project key (`ak_…`, dashboard.composio.dev). Set, every user's runs get a built-in `composio` MCP
    server for their apps (Gmail, Notion, …), wherever MCP is on (ADR-067). Unset, nothing changes."""
    todo_mcp_url: str = Field(default="", pattern=r"^(https?://\S+/mcp)?$")
    """Where our to-do MCP server is (ADR-107), such as `http://todo-mcp:8000/mcp`. The MCP page then offers it, and
    this one address may be private. The server itself reads it too, to know its own name. Empty: not offered."""
    todo_mcp_public_url: str = Field(
        default="", pattern=r"^(https://\S+/mcp|http://(localhost|127\.0\.0\.1):\d+/mcp)?$"
    )
    """The to-do MCP server's address from outside, such as `https://api.example.com/mcp`, for the user's own coding
    agents (ADR-108): the MCP page then makes keys for them. `https`, as a key travels in every request, or this
    machine. Empty: only agentspace's own agents reach the server."""
    mcp_admin_token: str | None = None
    """With the `local` backend, the secret the web page must send to add, change, delete or test MCP servers; those
    routes refuse all while unset. Not used with sandboxes, where a server can reach only its user's sandbox."""
    public_web_url: str | None = None
    """The web app's address as users open it (`https://app.example.com`), for the MCP sign-in redirect URI
    `<it>/api/mcp-oauth/callback` (ADR-047), and the only page allowed to open terminal sockets (ADR-062). Unset
    (local), the sign-in uses the address the browser came from and any page may open a socket with a ticket."""
    mcp_wait_seconds: float = 10
    """How long a run waits for its MCP servers to connect before going on without the slow ones."""
    mcp_call_timeout_seconds: float = 60
    """How long one MCP tool call may take."""
    mcp_idle_seconds: float = 600
    """Stop a session's MCP servers after this long without use."""
    supabase_url: str | None = None
    """The Supabase project (`https://<ref>.supabase.co`) whose sign-in tokens the API accepts (ADR-024).
    Unset = local mode: no login, anyone who reaches the API can use it."""
    secret_key: str | None = Field(default=None, min_length=32)
    """Encrypts users' MCP env values in the database (ADR-025); make one with `openssl rand -base64 32`.
    Unset = one is generated into `<data_dir>/secret.key`, next to the database it protects (fine locally only)."""
    auto_migrate: bool = True
    """Apply pending Alembic migrations when the app starts."""

    max_runs_per_user: int = Field(default=3, ge=1)
    """How many of one user's sessions may run at once (ADR-026)."""
    groups_enabled: bool = False
    """Offer group chats (ADR-110). Off until every worker knows them: an older one would run a group as a plain
    chat. Turning it off again refuses new messages to groups; what was said stays readable."""
    group_max_rounds: int = Field(default=3, ge=1)
    """How many rounds a group's members talk for on one message of the user's before the group pauses (ADR-110)."""
    group_max_replies: int = Field(default=10, ge=1)
    """How many replies its members may post on one message of the user's before the group pauses (ADR-110)."""
    group_turn_timeout_seconds: float = Field(default=900, gt=0)
    """The longest one member's turn may take, its waits for approvals included; past it the next member speaks."""
    max_schedules_per_user: int = Field(default=20, ge=1)
    """How many scheduled runs one user may keep (ADR-046)."""
    scheduler_tick_seconds: float = Field(default=15, gt=0)
    """How often each worker's scheduler looks for due schedules (ADR-046)."""
    max_terminals_per_user: int = Field(default=3, ge=1)
    """How many in-browser terminals one user may have open at once, across every chat and tab (ADR-062)."""
    terminal_idle_seconds: float = Field(default=900, gt=0)
    """A terminal nobody types into for this long is closed, so a forgotten tab can't keep a sandbox awake."""
    terminal_reconnect_seconds: float = Field(default=60, gt=0)
    """How long a terminal's shell waits for its browser to reconnect after the connection drops."""

    storage_bucket: str = ""
    """The S3-compatible bucket that holds the bytes of shown files and stored pictures (ADR-086); their rows keep
    only the object's key. Empty: the rows keep the bytes, as in local mode. Credentials come from the usual `AWS_*`
    variables, or from the ECS task role in production, never from a setting of ours."""
    storage_endpoint: str = ""
    """The bucket's endpoint for a store other than AWS S3, such as MinIO's `http://127.0.0.1:9000` or Supabase
    Storage's `https://<ref>.storage.supabase.co/storage/v1/s3`. Empty: AWS S3 in `storage_region`."""
    storage_region: str = ""
    """The bucket's region, such as `ap-southeast-1`. Empty: `AWS_REGION` from the environment."""
    max_transfers: int = Field(default=16, ge=1)
    """Big transfers (workspace file reads, shown files, exports) one server sends at once (ADR-086). Each is
    streamed in small pieces; past this many, a request waits up to `transfer_wait_seconds` for one to end, then is
    told the server is busy and to try again."""
    transfer_wait_seconds: float = Field(default=5, ge=0)
    """How long a transfer waits for a free slot before it is refused as busy."""

    enable_rate_limits: bool = True
    """Count every signed-in request against its user's budgets, and refuse it with a 429 past them (ADR-085)."""
    # Each budget is a token bucket per user (`rate_limits.py`), set as JSON, such as
    # AGENTSPACE_RATE_LIMIT_RUNS='{"per_minute": 2, "burst": 2}'. Sized from what the web app sends, with room to
    # spare, so a person never meets them: a script or a runaway client does.
    rate_limit_cheap: RateBudget = RateBudget(per_minute=600, burst=300)
    """Every route not marked otherwise: reads and writes of the app's own rows. A busy person sends about 150 a
    minute (three tabs, each polling a running chat's status every 3 s and its tasks every 2 s); opening a chat sends
    10-60 at once (the chat, a page of messages and their pictures, its undo points and tasks), and a browser that
    brings back five tabs, five of those."""
    rate_limit_sandbox: RateBudget = RateBudget(per_minute=300, burst=150)
    """Routes that reach a sandbox or another service with the user's keys (files, previews, terminals, MCP and
    Composio sign-ins, a key check) or send a large file (an export, an output). The files panel asks again for each
    open folder and file every time a tool writes, and the previews every 3 s: about 120 a minute while an agent
    writes a file a second with the panel open; an `@` search sends one each time typing pauses."""
    rate_limit_runs: RateBudget = RateBudget(per_minute=60, burst=30)
    """Routes that start, steer or answer a model run (send, continue, steer, follow-up, an approval, a branch, a
    playbook, an undo, an agent draft). A person sends a few a minute; answering a run's questions one after another
    sends a burst of 10 or so. `max_runs_per_user` still caps how many run at once."""
    rate_limit_todos: RateBudget = RateBudget(per_minute=120, burst=60)
    """A user's own programs calling the to-do MCP server from outside, all their keys together (ADR-108). A coding
    agent sends a handful of requests to connect, then one a tool call."""
    rate_limit_todo_addresses: RateBudget = RateBudget(per_minute=300, burst=100)
    """Everything one internet address sends the to-do MCP server, counted before its key is looked up, so guessing
    keys costs us no query past it (ADR-108). Above the user's budget: an office shares one address."""

    openrouter_api_key: str | None = Field(default=None, validation_alias="OPENROUTER_API_KEY")
    """Local mode only: copied into the local user's saved keys at startup if they have none (ADR-026).
    Runs never read it; every user, the local one too, pays with their own saved key."""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # Langfuse tracing (ADR-018): off unless both keys are set; the keys come from the project's settings page.
    langfuse_public_key: str | None = Field(default=None, validation_alias="LANGFUSE_PUBLIC_KEY")
    langfuse_secret_key: str | None = Field(default=None, validation_alias="LANGFUSE_SECRET_KEY")
    langfuse_base_url: str = Field(default="https://cloud.langfuse.com", validation_alias="LANGFUSE_BASE_URL")
    """The EU cloud by default; `https://us.cloud.langfuse.com` for the US one, or a self-hosted URL."""

    # Sentry error reporting (ADR-096): off unless the DSN is set. The SDK's own variable names, as Sentry documents.
    sentry_dsn: str | None = Field(default=None, validation_alias="SENTRY_DSN")
    """The project's DSN, from Sentry's Settings → Client Keys. Unset or empty: nothing is sent."""
    sentry_environment: str = Field(default="development", validation_alias="SENTRY_ENVIRONMENT")
    """`staging` or `production` where deployed (ADR-040), so their issues stay apart from a laptop's. `development`
    sends every request's trace; anything else a 10% sample."""
    sentry_release: str | None = Field(default=None, validation_alias="SENTRY_RELEASE")
    """The deployed code's version, so an issue shows which deploy brought it. Unset: the git commit, if any."""

    # TS: runs once the fields are parsed, like zod's .superRefine() on the whole object.
    @model_validator(mode="after")
    def _docker_has_an_open_network(self) -> Self:
        """Refuse a network policy that the Docker backend would silently not apply (ADR-106)."""
        if self.workspace_backend == "docker" and self.sandbox_network != "vendor_default":
            raise ValueError(
                f"AGENTSPACE_SANDBOX_NETWORK={self.sandbox_network} needs the daytona backend: Docker sandboxes "
                "always reach the whole internet. Remove it, or set AGENTSPACE_WORKSPACE_BACKEND=daytona"
            )
        return self

    @model_validator(mode="after")
    def _pool_fits_the_budget(self) -> Self:
        """Refuse pool settings that could open more connections than this process's budget (ADR-081)."""
        budget = self.database_connection_budget
        if budget is not None and self.database_connections > budget:
            raise ValueError(
                f"the database pool (AGENTSPACE_DATABASE_POOL_SIZE={self.database_pool_size}) and the heartbeat can "
                f"open {self.database_connections} connections, over this process's budget of {budget} "
                "(AGENTSPACE_DATABASE_CONNECTION_BUDGET): lower the pool size, or see ADR-081 to raise the budget"
            )
        return self

    @property
    def database_connections(self) -> int:
        """The most connections this process opens to `database_url`: the pool and as many again in overflow
        (`create_engine`) unless they go to the transaction pooler, and the heartbeat's (`create_heartbeat_engine`).

        An API server that leaves runs to workers opens no heartbeat connection (ADR-082); it is counted anyway, so
        its check errs on the safe side, and Terraform gives every task a budget of at least one (`database.tf`).
        """
        pool = 0 if self.database_transaction_pooler_port is not None else 2 * self.database_pool_size
        return pool + 1

    @property
    def rate_budgets(self) -> dict[BudgetName, RateBudget]:
        """Each budget by name, for the limiter."""
        return {
            "cheap": self.rate_limit_cheap,
            "sandbox": self.rate_limit_sandbox,
            "runs": self.rate_limit_runs,
            "todos": self.rate_limit_todos,
            "todo_addresses": self.rate_limit_todo_addresses,
        }

    @property
    def mcp_on(self) -> bool:
        """Whether saved MCP servers start: always in a sandbox, on this server only when switched on (ADR-036)."""
        return self.enable_mcp or self.workspace_backend != "local"

    # TS: @property makes a getter: `settings.resolved_skills_dir`, read without parentheses.
    @property
    def resolved_skills_dir(self) -> Path:
        """`skills_dir` if set, else the `skills` folder in `data_dir`."""
        return self.skills_dir or self.data_dir / "skills"

    @property
    def workspaces_dir(self) -> Path:
        """Parent folder of every session's workspace."""
        return self.data_dir / "workspaces"


# TS: @lru_cache memoizes the function, so every call returns the same Settings object (a lazy singleton).
@lru_cache
def get_settings() -> Settings:
    """The settings, read once per process."""
    return Settings()
