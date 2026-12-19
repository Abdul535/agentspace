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
}

variable "worker_slots" {
  description = "Runs one worker task drives at once (AGENTSPACE_WORKER_CONCURRENCY)."
  type        = number
  default     = 8
}

variable "alert_email" {
  description = "Email for alarms (runs waiting too long, no worker reporting). Empty: alarms show in the console only."
  type        = string
  default     = ""
}
