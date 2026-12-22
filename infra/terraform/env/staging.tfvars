# Staging: the `dev` branch, at https://api-staging.hackerlab.network (ADR-040). Used by `ENV=staging infra/terraform/tf.sh`.
# Smaller than production: one worker is enough to check a release.
env           = "staging"
api_subdomain = "api-staging"
# The staging Supabase project's URL (Supabase → Project Settings → API). `plan` refuses until it is set.
supabase_url = "https://ytgxjazvpjosmcuqtkat.supabase.co"
workers_max  = 1
# Each task's pool through the transaction pooler, so every task fits the session pooler's pool size (ADR-081).
# Before the first apply with it, check the pooler settings this budget assumes: ADR-081, "Owner steps".
db_transaction_pooler = true
