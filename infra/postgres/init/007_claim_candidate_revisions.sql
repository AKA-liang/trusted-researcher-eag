DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'claim_candidate_id_task_unique'
    ) THEN
        ALTER TABLE claim_candidate
            ADD CONSTRAINT claim_candidate_id_task_unique UNIQUE (id, task_id);
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS claim_candidate_revision (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    candidate_id uuid NOT NULL,
    revision_no integer NOT NULL CHECK (revision_no >= 1),
    parent_revision_id uuid,
    source_kind text NOT NULL,
    actor_id text NOT NULL,
    model_run_id uuid REFERENCES model_run(id),
    candidate_payload jsonb NOT NULL,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    change_reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (candidate_id, revision_no),
    UNIQUE (candidate_id, content_sha256),
    UNIQUE (id, task_id, candidate_id),
    FOREIGN KEY (candidate_id, task_id)
        REFERENCES claim_candidate(id, task_id),
    FOREIGN KEY (parent_revision_id, task_id, candidate_id)
        REFERENCES claim_candidate_revision(id, task_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS claim_candidate_validation_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    candidate_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    gate_algorithm_version text NOT NULL,
    gate_status text NOT NULL CHECK (gate_status IN ('passed', 'repair', 'rejected')),
    validation jsonb NOT NULL,
    validation_sha256 text NOT NULL CHECK (validation_sha256 ~ '^[0-9a-f]{64}$'),
    actor_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT claim_candidate_validation_dedupe_unique
        UNIQUE (revision_id, gate_algorithm_version, validation_sha256),
    FOREIGN KEY (revision_id, task_id, candidate_id)
        REFERENCES claim_candidate_revision(id, task_id, candidate_id)
);

ALTER TABLE claim_candidate_validation_run
    ADD COLUMN IF NOT EXISTS validation_sha256 text;
ALTER TABLE claim_candidate_validation_run
    ALTER COLUMN validation_sha256 SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'claim_candidate_validation_dedupe_unique'
    ) THEN
        ALTER TABLE claim_candidate_validation_run
            ADD CONSTRAINT claim_candidate_validation_dedupe_unique
            UNIQUE (revision_id, gate_algorithm_version, validation_sha256);
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS claim_repair_attempt (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    repair_spec_id text NOT NULL,
    task_id uuid NOT NULL REFERENCES research_task(id),
    candidate_id uuid NOT NULL,
    from_revision_id uuid NOT NULL,
    to_revision_id uuid NOT NULL,
    actor_id text NOT NULL,
    method text NOT NULL,
    status text NOT NULL CHECK (status IN ('applied', 'failed', 'rejected')),
    failure_reasons_before jsonb NOT NULL,
    proposed_changes jsonb NOT NULL,
    field_diff jsonb NOT NULL,
    rationale text NOT NULL,
    result_gate_status text NOT NULL CHECK (result_gate_status IN ('passed', 'repair', 'rejected')),
    validation_after jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT claim_repair_attempt_task_spec_unique UNIQUE (task_id, repair_spec_id),
    FOREIGN KEY (from_revision_id, task_id, candidate_id)
        REFERENCES claim_candidate_revision(id, task_id, candidate_id),
    FOREIGN KEY (to_revision_id, task_id, candidate_id)
        REFERENCES claim_candidate_revision(id, task_id, candidate_id)
);

ALTER TABLE claim_repair_attempt
    ADD COLUMN IF NOT EXISTS repair_spec_id text;
ALTER TABLE claim_repair_attempt
    ALTER COLUMN repair_spec_id SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'claim_repair_attempt_task_spec_unique'
    ) THEN
        ALTER TABLE claim_repair_attempt
            ADD CONSTRAINT claim_repair_attempt_task_spec_unique
            UNIQUE (task_id, repair_spec_id);
    END IF;
END;
$$;

ALTER TABLE claim_candidate
    ADD COLUMN IF NOT EXISTS current_revision_id uuid;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'claim_candidate_current_revision_fk'
    ) THEN
        ALTER TABLE claim_candidate
            ADD CONSTRAINT claim_candidate_current_revision_fk
            FOREIGN KEY (current_revision_id, task_id, id)
            REFERENCES claim_candidate_revision(id, task_id, candidate_id);
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS claim_candidate_revision_task_idx
    ON claim_candidate_revision(task_id, candidate_id, revision_no);
CREATE INDEX IF NOT EXISTS claim_candidate_validation_revision_idx
    ON claim_candidate_validation_run(revision_id, created_at);
CREATE INDEX IF NOT EXISTS claim_repair_attempt_candidate_idx
    ON claim_repair_attempt(task_id, candidate_id, created_at);

CREATE OR REPLACE FUNCTION reject_claim_history_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS claim_candidate_revision_no_update ON claim_candidate_revision;
CREATE TRIGGER claim_candidate_revision_no_update
BEFORE UPDATE OR DELETE ON claim_candidate_revision
FOR EACH ROW EXECUTE FUNCTION reject_claim_history_mutation();

DROP TRIGGER IF EXISTS claim_candidate_validation_no_update ON claim_candidate_validation_run;
CREATE TRIGGER claim_candidate_validation_no_update
BEFORE UPDATE OR DELETE ON claim_candidate_validation_run
FOR EACH ROW EXECUTE FUNCTION reject_claim_history_mutation();

DROP TRIGGER IF EXISTS claim_repair_attempt_no_update ON claim_repair_attempt;
CREATE TRIGGER claim_repair_attempt_no_update
BEFORE UPDATE OR DELETE ON claim_repair_attempt
FOR EACH ROW EXECUTE FUNCTION reject_claim_history_mutation();
