# Staging: the `dev` branch, at https://api-staging.hackerlab.network (ADR-040). Used by `ENV=staging infra/terraform/tf.sh`.
# Smaller than production: one worker is enough to check a release.
env           = "staging"
api_subdomain = "api-staging"
# The staging Supabase project's URL (Supabase → Project Settings → API). `plan` refuses until it is set.
supabase_url = "https://ytgxjazvpjosmcuqtkat.supabase.co"
workers_max  = 1
