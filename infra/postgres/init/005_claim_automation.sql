ALTER TABLE model_run ADD COLUMN IF NOT EXISTS latency_ms numeric
    CHECK (latency_ms IS NULL OR latency_ms >= 0);
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS input_tokens integer
    CHECK (input_tokens IS NULL OR input_tokens >= 0);
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS output_tokens integer
    CHECK (output_tokens IS NULL OR output_tokens >= 0);
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS total_tokens integer
    CHECK (total_tokens IS NULL OR total_tokens >= 0);
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS estimated_cost numeric
    CHECK (estimated_cost IS NULL OR estimated_cost >= 0);
ALTER TABLE model_run ADD COLUMN IF NOT EXISTS request_metadata jsonb NOT NULL DEFAULT '{}'::jsonb;

CREATE TABLE IF NOT EXISTS claim_candidate (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    external_id text NOT NULL,
    model_run_id uuid NOT NULL REFERENCES model_run(id),
    statement text NOT NULL,
    source_language_statement text NOT NULL,
    claim_type text NOT NULL CHECK (claim_type IN (
        'quantitative', 'capability', 'policy', 'retention', 'audit', 'limitation', 'conflict'
    )),
    subject text NOT NULL,
    temporal_scope text,
    numeric_value text,
    unit text,
    billing_basis text,
    qualifiers jsonb NOT NULL DEFAULT '[]'::jsonb,
    materiality text NOT NULL CHECK (materiality IN ('material', 'non_material')),
    model_confidence numeric(4, 3) NOT NULL CHECK (model_confidence >= 0 AND model_confidence <= 1),
    status text NOT NULL DEFAULT 'proposed' CHECK (status = 'proposed'),
    gate_status text NOT NULL CHECK (gate_status IN ('passed', 'repair', 'rejected')),
    validation jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, external_id)
);

CREATE TABLE IF NOT EXISTS claim_candidate_evidence (
    candidate_id uuid NOT NULL REFERENCES claim_candidate(id),
    evidence_span_id uuid NOT NULL REFERENCES evidence_span(id),
    relation text NOT NULL CHECK (relation IN ('supports', 'refutes', 'qualifies', 'context')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (candidate_id, evidence_span_id, relation)
);

CREATE INDEX IF NOT EXISTS claim_candidate_task_gate_idx
    ON claim_candidate(task_id, gate_status, created_at);
CREATE INDEX IF NOT EXISTS claim_candidate_model_run_idx
    ON claim_candidate(model_run_id);
