# Inputs. The defaults are production's values; none of them is a secret.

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
  description = "The API answers at <api_subdomain>.<zone>."
  type        = string
  default     = "api"
}

variable "supabase_url" {
  description = "The Supabase project whose sign-in tokens the API accepts (AGENTSPACE_SUPABASE_URL)."
  type        = string
  default     = "https://pahaqzlwyfalonosbxxd.supabase.co"
}

variable "sandboxes_enabled" {
  description = "Run each session's tools in its own Daytona sandbox (ADR-035): makes the Daytona key secret and turns the backend on."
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
