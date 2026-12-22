# Production: the `main` branch, at https://api.hackerlab.network (ADR-040). Used by `ENV=prod infra/terraform/tf.sh`.
env           = "prod"
api_subdomain = "api"
supabase_url  = "https://pahaqzlwyfalonosbxxd.supabase.co"
workers_max   = 4
# The most API tasks the database budget allows beside 4 workers: 2 × (6 + 4) × 10 = 200 transaction pooler
# connections during a deploy (database.tf, ADR-082). Running more workers means lowering this.
api_max = 6
# Each task's pool through the transaction pooler, so every task fits the session pooler's pool size (ADR-081).
# Before the first apply with it, check the pooler settings this budget assumes: ADR-081, "Owner steps".
db_transaction_pooler = true
