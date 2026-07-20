ALTER TABLE model_run ADD COLUMN IF NOT EXISTS prompt_cache_hit_tokens integer
    CHECK (prompt_cache_hit_tokens IS NULL OR prompt_cache_hit_tokens >= 0);
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS prompt_cache_miss_tokens integer
    CHECK (prompt_cache_miss_tokens IS NULL OR prompt_cache_miss_tokens >= 0);
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS cost_currency text;
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS cost_basis text;
