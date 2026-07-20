DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'artifact_task_id_id_unique'
    ) THEN
        ALTER TABLE artifact ADD CONSTRAINT artifact_task_id_id_unique UNIQUE (task_id, id);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'evidence_span_task_artifact_fk'
    ) THEN
        ALTER TABLE evidence_span
            ADD CONSTRAINT evidence_span_task_artifact_fk
            FOREIGN KEY (task_id, artifact_id) REFERENCES artifact(task_id, id);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'counterevidence_query_task_id_id_unique'
    ) AND to_regclass('public.counterevidence_query') IS NOT NULL THEN
        ALTER TABLE counterevidence_query
            ADD CONSTRAINT counterevidence_query_task_id_id_unique UNIQUE (task_id, id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS counterevidence_query (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    external_id text NOT NULL,
    claim_external_ids text[] NOT NULL,
    dimension text NOT NULL
        CHECK (dimension IN ('price', 'privacy_mode', 'training', 'retention', 'audit')),
    strategy text NOT NULL
        CHECK (strategy IN ('direct_refutation', 'scope_limit', 'change_history', 'alternative_explanation')),
    query_text text NOT NULL,
    language text NOT NULL,
    freshness text,
    include_domains text[] NOT NULL DEFAULT '{}',
    exclude_domains text[] NOT NULL DEFAULT '{}',
    spec_hash text NOT NULL CHECK (spec_hash ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, external_id),
    UNIQUE (task_id, spec_hash),
    UNIQUE (task_id, id)
);

CREATE TABLE IF NOT EXISTS counterevidence_attempt (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    query_id uuid NOT NULL,
    provider text NOT NULL,
    attempt_no integer NOT NULL CHECK (attempt_no >= 1),
    status text NOT NULL CHECK (status IN ('success', 'empty', 'failed')),
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    request_id text,
    elapsed_ms numeric CHECK (elapsed_ms IS NULL OR elapsed_ms >= 0),
    candidate_count integer NOT NULL DEFAULT 0 CHECK (candidate_count >= 0),
    unique_domain_count integer NOT NULL DEFAULT 0 CHECK (unique_domain_count >= 0),
    unique_cluster_count integer CHECK (unique_cluster_count IS NULL OR unique_cluster_count >= 0),
    error_code text,
    estimated_cost numeric CHECK (estimated_cost IS NULL OR estimated_cost >= 0),
    result_artifact_id uuid REFERENCES artifact(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (query_id, provider, attempt_no),
    FOREIGN KEY (task_id, query_id) REFERENCES counterevidence_query(task_id, id)
);

CREATE TABLE IF NOT EXISTS claim_research_state (
    task_id uuid NOT NULL REFERENCES research_task(id),
    claim_id uuid NOT NULL REFERENCES claim(id),
    claim_external_id text NOT NULL,
    dimension text NOT NULL
        CHECK (dimension IN ('price', 'privacy_mode', 'training', 'retention', 'audit')),
    materiality text NOT NULL CHECK (materiality IN ('material', 'non_material')),
    verification_level text NOT NULL
        CHECK (verification_level IN (
            'vendor_stated', 'independently_corroborated', 'independently_tested',
            'contract_verified', 'audit_verified', 'unknown'
        )),
    counterevidence_status text NOT NULL
        CHECK (counterevidence_status IN (
            'not_started', 'searching', 'no_counterevidence_found',
            'conflict_found', 'insufficient_evidence'
        )),
    last_coverage_artifact_id uuid REFERENCES artifact(id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id, claim_id),
    UNIQUE (task_id, claim_external_id)
);

CREATE TABLE IF NOT EXISTS evidence_gap (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    external_id text NOT NULL,
    claim_external_ids text[] NOT NULL,
    dimension text NOT NULL
        CHECK (dimension IN ('price', 'privacy_mode', 'training', 'retention', 'audit')),
    gap_type text NOT NULL
        CHECK (gap_type IN (
            'inaccessible', 'paywalled', 'requires_request', 'not_public',
            'acquisition_failed', 'independence_unverified', 'evidence_absent'
        )),
    description text NOT NULL,
    source_url text,
    access_status text,
    next_action text NOT NULL,
    status text NOT NULL CHECK (status IN ('open', 'resolved', 'accepted_unknown')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, external_id)
);

CREATE INDEX IF NOT EXISTS counterevidence_query_task_dimension_idx
    ON counterevidence_query(task_id, dimension, strategy);
CREATE INDEX IF NOT EXISTS counterevidence_attempt_task_query_idx
    ON counterevidence_attempt(task_id, query_id, provider);
CREATE INDEX IF NOT EXISTS claim_research_state_task_status_idx
    ON claim_research_state(task_id, counterevidence_status);
CREATE INDEX IF NOT EXISTS evidence_gap_task_status_idx
    ON evidence_gap(task_id, status);

CREATE UNIQUE INDEX IF NOT EXISTS conflict_task_topic_unique_idx ON conflict(task_id, topic);
