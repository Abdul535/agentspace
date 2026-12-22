# The database connection budget (ADR-081): the most connections every API and worker task could open at once,
# checked against what the project's Supabase poolers serve, so a change to the task counts or the pool size can't
# go over it unnoticed. Past it, Supavisor makes a new connection wait, then refuses it, and requests fail.

locals {
  # A rolling deploy starts the new tasks before it stops the old ones (deployment_maximum_percent = 200).
  db_tasks = 2 * (var.api_max + var.workers_max)
  # Kept free on the session pooler: the migration task's connection (`deploy.sh`) and one for a person (psql).
  db_reserved = 2
  # Each task's pool and as many again in overflow (AGENTSPACE_DATABASE_POOL_SIZE)...
  db_pool_connections = 2 * var.db_pool_size
  # ...and the heartbeat's own connection (ADR-079), which stays on the session pooler either way.
  db_session_per_task = var.db_transaction_pooler ? 1 : local.db_pool_connections + 1
  db_session_peak     = local.db_tasks * local.db_session_per_task + local.db_reserved
  db_transaction_peak = var.db_transaction_pooler ? local.db_tasks * local.db_pool_connections : 0
  # Each task's share of the session pooler: a task whose own settings could open more refuses to start.
  db_session_share = floor((var.db_session_clients - local.db_reserved) / local.db_tasks)

  database_environment = concat(
    [
      { name = "AGENTSPACE_DATABASE_POOL_SIZE", value = tostring(var.db_pool_size) },
      { name = "AGENTSPACE_DATABASE_CONNECTION_BUDGET", value = tostring(local.db_session_share) },
    ],
    var.db_transaction_pooler ? [{ name = "AGENTSPACE_DATABASE_TRANSACTION_POOLER_PORT", value = "6543" }] : [],
  )
}

# Holds nothing: its checks stop `plan` when the budget doesn't fit.
resource "terraform_data" "database_budget" {
  lifecycle {
    precondition {
      condition     = local.db_session_peak <= var.db_session_clients
      error_message = "Over the database budget (ADR-081): during a deploy, ${local.db_tasks} tasks (api_max + workers_max, twice) and the ${local.db_reserved} connections kept free could need ${local.db_session_peak} session pooler connections, and it serves ${var.db_session_clients} (db_session_clients). Turn on db_transaction_pooler; or lower workers_max, api_max or db_pool_size; or raise the Pool Size in Supabase first, then db_session_clients."
    }
    precondition {
      condition     = local.db_transaction_peak <= var.db_transaction_clients
      error_message = "Over the database budget (ADR-081): during a deploy, ${local.db_tasks} tasks (api_max + workers_max, twice) could need ${local.db_transaction_peak} transaction pooler connections, and it serves ${var.db_transaction_clients} (db_transaction_clients, the compute size's Max Client Connections). Lower workers_max, api_max or db_pool_size; or move to a larger compute size first, then raise db_transaction_clients."
    }
  }
}
