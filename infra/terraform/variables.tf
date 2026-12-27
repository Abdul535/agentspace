# Inputs. Each environment sets its own in `env/<env>.tfvars` (ADR-040); none of them is a secret.

variable "env" {
  description = "Which environment this is: staging (the `dev` branch) or prod (the `main` branch). Names every resource."
  type        = string
  validation {
    condition     = contains(["staging", "prod"], var.env)
    error_message = "env must be \"staging\" or \"prod\". Run Terraform through `infra/terraform/tf.sh`, which picks env/<env>.tfvars."
  }
}

locals {
  # Starts every name (cluster, services, log groups, secrets, load balancer), so the two environments never collide.
  name = "agentspace-${var.env}"
}

variable "region" {
  description = "AWS region: the same as Upstash Redis and Supabase Postgres (Singapore), so each call stays close."
  type        = string
  default     = "ap-southeast-1"
}

variable "zone" {
  description = "The Cloudflare DNS zone (the domain)."
  type        = string
  default     = "hackerlab.network"
}

variable "api_subdomain" {
  description = "The API answers at <api_subdomain>.<zone>: `api` for prod, `api-staging` for staging."
  type        = string
}

variable "supabase_url" {
  description = "The Supabase project whose sign-in tokens the API accepts (AGENTSPACE_SUPABASE_URL). One project per environment."
  type        = string
  validation {
    condition     = !strcontains(var.supabase_url, "SET-ME")
    error_message = "Set supabase_url in env/${var.env}.tfvars to this environment's own Supabase project (Supabase → Project Settings → API → Project URL). See infra/README.md, \"Things only the owner can do\"."
  }
  validation {
    # The placeholder fails only the rule above, so its message is the one shown.
    condition     = strcontains(var.supabase_url, "SET-ME") || can(regex("^https://[a-z0-9]+\\.supabase\\.co$", var.supabase_url))
    error_message = "supabase_url must look like https://<project ref>.supabase.co, with no trailing slash."
  }
  # Staging on production's project would let staging sign in production's users and share its data.
  validation {
    condition     = var.env == "prod" || var.supabase_url != "https://pahaqzlwyfalonosbxxd.supabase.co"
    error_message = "This is production's Supabase project. Staging needs its own, so it never touches real users."
  }
}

variable "sandboxes_enabled" {
  description = "Run each session's tools in its own Daytona sandbox (ADR-035), on the user's own Daytona account with the key they save in the app (ADR-072)."
  type        = bool
  default     = false
}

variable "langfuse_enabled" {
  description = "Make the Langfuse key secrets and pass them to the API (tracing, ADR-018)."
  type        = bool
  default     = false
}

variable "sentry_dsn" {
  description = "The agentspace-api Sentry project's DSN (error reporting, ADR-096). Empty: nothing is sent."
  type        = string
  default     = ""
}

variable "workers_min" {
  description = "Fewest worker tasks. At least 1: workers report the queue the scaling policy reads (workers.tf)."
  type        = number
  default     = 1
  validation {
    condition     = var.workers_min >= 1
    error_message = "workers_min must be at least 1, or nothing would report the queue to scale back up on."
  }
}

variable "workers_max" {
  description = "Most worker tasks the scaling policy may run; caps the bill and the load on Postgres and Redis."
  type        = number
  default     = 4
  validation {
    condition     = var.workers_max >= var.workers_min
    error_message = "workers_max must be at least workers_min."
  }
}

variable "worker_slots" {
  description = "Runs one worker task drives at once (AGENTSPACE_WORKER_CONCURRENCY)."
  type        = number
  default     = 8
}

variable "api_min" {
  description = "Fewest API tasks the scaling policies keep (ecs.tf, ADR-082). Two, so when a task crashes or is stopped, another is already serving and its streams resume there at once."
  type        = number
  default     = 2
  validation {
    condition     = var.api_min >= 1
    error_message = "api_min must be at least 1."
  }
}

variable "api_max" {
  description = "Most API tasks the scaling policies may run (ecs.tf, ADR-082); caps the bill. Each task has its own database pool, so the database budget (database.tf) limits how high it can go."
  type        = number
  default     = 4
  validation {
    condition     = var.api_max >= var.api_min
    error_message = "api_max must be at least api_min."
  }
}

variable "db_pool_size" {
  description = "Database connections each API and worker task keeps open, and as many more when it's busy (AGENTSPACE_DATABASE_POOL_SIZE). Counted in the database budget (database.tf)."
  type        = number
  default     = 5
  validation {
    condition     = var.db_pool_size >= 1
    error_message = "db_pool_size must be at least 1."
  }
}

variable "db_transaction_pooler" {
  description = "Send each task's pool through Supabase's transaction pooler (port 6543 on DATABASE_URL's host), where every task shares a few Postgres connections, instead of the session pooler, where each is a Postgres connection of its own (ADR-081)."
  type        = bool
  default     = false
}

variable "db_session_clients" {
  description = "Clients the session pooler (DATABASE_URL) serves at once, each one a Postgres connection: the project's Pool Size (Supabase → Database → Settings → Connection pooling; 15 by default up to the Medium compute size)."
  type        = number
  default     = 15
}

variable "db_transaction_clients" {
  description = "Clients the transaction pooler serves at once: the project's Max Client Connections (Supabase → Database → Settings → Connection pooling; 200 on the Nano and Micro compute sizes, 400 on Small)."
  type        = number
  default     = 200
}

variable "alert_email" {
  description = "Email for alarms (runs waiting too long, no worker reporting). Empty: alarms show in the console only."
  type        = string
  default     = ""
}
