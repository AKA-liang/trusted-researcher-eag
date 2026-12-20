CREATE TABLE IF NOT EXISTS task_dataset (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    logical_name text NOT NULL CHECK (logical_name ~ '^[a-z][a-z0-9_]{0,99}$'),
    dataset_kind text NOT NULL CHECK (
        dataset_kind IN (
            'artifact_catalog', 'source_inventory', 'evidence_blocks',
            'research_dimensions', 'claims', 'conflicts', 'wiki_pages',
            'analysis_result', 'custom'
        )
    ),
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    schema_definition jsonb NOT NULL DEFAULT '{}'::jsonb,
    row_count bigint NOT NULL DEFAULT 0 CHECK (row_count >= 0),
    source_artifact_ids uuid[] NOT NULL DEFAULT '{}',
    data_artifact_id uuid,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL DEFAULT 'ready'
        CHECK (status IN ('building', 'ready', 'degraded', 'superseded', 'failed')),
    quality_summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, logical_name, version),
    UNIQUE (task_id, id),
    FOREIGN KEY (task_id, data_artifact_id) REFERENCES artifact(task_id, id)
);

CREATE TABLE IF NOT EXISTS task_data_record (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES research_task(id),
    dataset_id uuid NOT NULL,
    record_key text NOT NULL,
    record jsonb NOT NULL,
    provenance jsonb NOT NULL DEFAULT '{}'::jsonb,
    quality jsonb NOT NULL DEFAULT '{}'::jsonb,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, dataset_id, record_key),
    FOREIGN KEY (task_id, dataset_id) REFERENCES task_dataset(task_id, id)
);

CREATE TABLE IF NOT EXISTS task_analysis_plan (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    question text NOT NULL,
    data_profile jsonb NOT NULL,
    plan jsonb NOT NULL,
    planner_kind text NOT NULL CHECK (
        planner_kind IN ('deterministic_fallback', 'model_refined', 'human')
    ),
    planner_provider text,
    planner_model text,
    input_artifact_id uuid,
    output_artifact_id uuid,
    status text NOT NULL DEFAULT 'planned'
        CHECK (status IN ('planned', 'running', 'completed', 'completed_with_gaps', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    UNIQUE (task_id, version),
    UNIQUE (task_id, id),
    FOREIGN KEY (task_id, input_artifact_id) REFERENCES artifact(task_id, id),
    FOREIGN KEY (task_id, output_artifact_id) REFERENCES artifact(task_id, id)
);

CREATE TABLE IF NOT EXISTS task_analysis_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    plan_id uuid NOT NULL,
    step_id text NOT NULL,
    method text NOT NULL,
    status text NOT NULL CHECK (
        status IN ('running', 'completed', 'skipped', 'failed')
    ),
    input_dataset_ids uuid[] NOT NULL DEFAULT '{}',
    result_artifact_id uuid,
    result_summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    quality_checks jsonb NOT NULL DEFAULT '{}'::jsonb,
    error_code text,
    started_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    UNIQUE (task_id, plan_id, step_id),
    FOREIGN KEY (task_id, plan_id) REFERENCES task_analysis_plan(task_id, id),
    FOREIGN KEY (task_id, result_artifact_id) REFERENCES artifact(task_id, id)
);

CREATE INDEX IF NOT EXISTS task_dataset_task_kind_idx
    ON task_dataset(task_id, dataset_kind, version);
CREATE INDEX IF NOT EXISTS task_data_record_dataset_idx
    ON task_data_record(task_id, dataset_id, id);
CREATE INDEX IF NOT EXISTS task_data_record_json_gin_idx
    ON task_data_record USING gin(record);
CREATE INDEX IF NOT EXISTS task_analysis_plan_task_idx
    ON task_analysis_plan(task_id, version);
CREATE INDEX IF NOT EXISTS task_analysis_run_task_idx
    ON task_analysis_run(task_id, method, status);
