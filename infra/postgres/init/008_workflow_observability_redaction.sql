ALTER TABLE artifact
    ADD COLUMN IF NOT EXISTS access_policy jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE evidence_span
    ADD COLUMN IF NOT EXISTS sensitivity text;
UPDATE evidence_span AS evidence
SET sensitivity = artifact.sensitivity
FROM artifact
WHERE evidence.artifact_id = artifact.id AND evidence.sensitivity IS NULL;
ALTER TABLE evidence_span ALTER COLUMN sensitivity SET NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'evidence_span_sensitivity_check'
    ) THEN
        ALTER TABLE evidence_span ADD CONSTRAINT evidence_span_sensitivity_check
            CHECK (sensitivity IN ('public', 'internal', 'confidential', 'restricted'));
    END IF;
END;
$$;
ALTER TABLE evidence_span
    ADD COLUMN IF NOT EXISTS access_policy jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE claim ADD COLUMN IF NOT EXISTS sensitivity text;
UPDATE claim AS item
SET sensitivity = task.sensitivity
FROM research_task AS task
WHERE item.task_id = task.id AND item.sensitivity IS NULL;
ALTER TABLE claim ALTER COLUMN sensitivity SET NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'claim_sensitivity_check'
    ) THEN
        ALTER TABLE claim ADD CONSTRAINT claim_sensitivity_check
            CHECK (sensitivity IN ('public', 'internal', 'confidential', 'restricted'));
    END IF;
END;
$$;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS access_policy jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE claim_candidate ADD COLUMN IF NOT EXISTS sensitivity text;
UPDATE claim_candidate AS item
SET sensitivity = task.sensitivity
FROM research_task AS task
WHERE item.task_id = task.id AND item.sensitivity IS NULL;
ALTER TABLE claim_candidate ALTER COLUMN sensitivity SET NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'claim_candidate_sensitivity_check'
    ) THEN
        ALTER TABLE claim_candidate ADD CONSTRAINT claim_candidate_sensitivity_check
            CHECK (sensitivity IN ('public', 'internal', 'confidential', 'restricted'));
    END IF;
END;
$$;
ALTER TABLE claim_candidate
    ADD COLUMN IF NOT EXISTS access_policy jsonb NOT NULL DEFAULT '{}'::jsonb;

INSERT INTO task_member (task_id, principal_id, role, can_view_raw)
SELECT id, created_by, 'owner', true
FROM research_task
ON CONFLICT (task_id, principal_id) DO UPDATE SET
    role = 'owner',
    can_view_raw = true;

CREATE TABLE IF NOT EXISTS workflow_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    workflow_id text NOT NULL,
    spec_sha256 text NOT NULL CHECK (spec_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('running', 'interrupted', 'completed', 'failed')),
    current_stage text,
    started_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    UNIQUE (task_id, workflow_id, spec_sha256)
);

CREATE TABLE IF NOT EXISTS workflow_checkpoint (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    workflow_run_id uuid NOT NULL REFERENCES workflow_run(id),
    stage text NOT NULL CHECK (stage IN (
        'planning', 'discovery', 'acquisition', 'parsing', 'source_assessment',
        'claim_generation', 'counterevidence', 'validation', 'report'
    )),
    idempotency_key text NOT NULL,
    input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('running', 'interrupted', 'completed', 'failed')),
    attempt_count integer NOT NULL DEFAULT 1 CHECK (attempt_count >= 1),
    output_artifact_ids uuid[] NOT NULL DEFAULT '{}',
    metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
    error_code text,
    started_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    UNIQUE (workflow_run_id, stage),
    UNIQUE (task_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS operation_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    workflow_run_id uuid REFERENCES workflow_run(id),
    stage text NOT NULL,
    component_type text NOT NULL CHECK (component_type IN (
        'provider', 'browser', 'parser', 'model', 'redaction', 'workflow'
    )),
    component_name text NOT NULL,
    operation text NOT NULL,
    idempotency_key text NOT NULL,
    attempt_no integer NOT NULL CHECK (attempt_no >= 1),
    status text NOT NULL CHECK (status IN (
        'running', 'succeeded', 'failed', 'degraded', 'interrupted', 'skipped'
    )),
    started_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    latency_ms numeric CHECK (latency_ms IS NULL OR latency_ms >= 0),
    error_code text,
    retry_of uuid REFERENCES operation_run(id),
    input_artifact_ids uuid[] NOT NULL DEFAULT '{}',
    output_artifact_ids uuid[] NOT NULL DEFAULT '{}',
    items_in integer CHECK (items_in IS NULL OR items_in >= 0),
    items_out integer CHECK (items_out IS NULL OR items_out >= 0),
    input_tokens integer CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens integer CHECK (output_tokens IS NULL OR output_tokens >= 0),
    estimated_cost numeric CHECK (estimated_cost IS NULL OR estimated_cost >= 0),
    cost_currency text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (task_id, idempotency_key, attempt_no)
);

ALTER TABLE redaction_projection ADD COLUMN IF NOT EXISTS rules_sha256 text;
ALTER TABLE redaction_projection ADD COLUMN IF NOT EXISTS source_sha256 text;
ALTER TABLE redaction_projection ADD COLUMN IF NOT EXISTS projected_sha256 text;
ALTER TABLE redaction_projection
    ADD COLUMN IF NOT EXISTS redaction_counts jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE redaction_projection ADD COLUMN IF NOT EXISTS generator_version text;

CREATE INDEX IF NOT EXISTS workflow_run_task_idx
    ON workflow_run(task_id, updated_at);
CREATE INDEX IF NOT EXISTS workflow_checkpoint_resume_idx
    ON workflow_checkpoint(workflow_run_id, status, stage);
CREATE INDEX IF NOT EXISTS operation_run_task_component_idx
    ON operation_run(task_id, component_type, started_at);
CREATE INDEX IF NOT EXISTS evidence_span_task_sensitivity_idx
    ON evidence_span(task_id, sensitivity);
CREATE INDEX IF NOT EXISTS claim_task_sensitivity_idx
    ON claim(task_id, sensitivity);
