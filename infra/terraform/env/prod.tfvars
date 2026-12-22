# Production: the `main` branch, at https://api.hackerlab.network (ADR-040). Used by `ENV=prod infra/terraform/tf.sh`.
env           = "prod"
api_subdomain = "api"
supabase_url  = "https://pahaqzlwyfalonosbxxd.supabase.co"
workers_max   = 4
# Each task's pool through the transaction pooler, so every task fits the session pooler's pool size (ADR-081).
# Before the first apply with it, check the pooler settings this budget assumes: ADR-081, "Owner steps".
db_transaction_pooler = true
