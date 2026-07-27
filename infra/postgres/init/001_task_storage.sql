CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE research_task (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    title text NOT NULL,
    task_type text NOT NULL,
    status text NOT NULL DEFAULT 'created'
        CHECK (status IN (
            'created', 'queued', 'intake', 'running', 'paused',
            'review', 'completed', 'failed', 'archived'
        )),
    sensitivity text NOT NULL DEFAULT 'public'
        CHECK (sensitivity IN ('public', 'internal', 'confidential', 'restricted')),
    created_by text NOT NULL,
    policy jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE TABLE task_member (
    task_id uuid NOT NULL REFERENCES research_task(id),
    principal_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('owner', 'analyst', 'reviewer', 'viewer')),
    can_view_raw boolean NOT NULL DEFAULT false,
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id, principal_id)
);

CREATE TABLE artifact (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    artifact_kind text NOT NULL,
    object_key text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    content_type text,
    byte_length bigint CHECK (byte_length IS NULL OR byte_length >= 0),
    sensitivity text NOT NULL
        CHECK (sensitivity IN ('public', 'internal', 'confidential', 'restricted')),
    source_url text,
    encryption_key_ref text,
    parent_artifact_id uuid REFERENCES artifact(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, object_key),
    UNIQUE (task_id, sha256, artifact_kind)
);

COMMENT ON COLUMN artifact.object_key IS
    'Required layout: tasks/{task_id}/artifacts/{artifact_id}/{filename}; bucket versioning is enabled.';
COMMENT ON COLUMN artifact.encryption_key_ref IS
    'Opaque reference only. Encryption keys and provider credentials must never be stored in this database.';

CREATE TABLE evidence_span (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    artifact_id uuid NOT NULL REFERENCES artifact(id),
    exact_quote text NOT NULL,
    quote_sha256 text NOT NULL CHECK (quote_sha256 ~ '^[0-9a-f]{64}$'),
    locator jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE model_run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    provider text NOT NULL,
    model text NOT NULL,
    purpose text NOT NULL,
    prompt_template_sha256 text NOT NULL CHECK (prompt_template_sha256 ~ '^[0-9a-f]{64}$'),
    input_artifact_ids uuid[] NOT NULL DEFAULT '{}',
    output_artifact_id uuid REFERENCES artifact(id),
    raw_sensitive_data_sent boolean NOT NULL DEFAULT false,
    policy_decision jsonb NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    error_code text
);

CREATE TABLE redaction_projection (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    source_artifact_id uuid NOT NULL REFERENCES artifact(id),
    projected_artifact_id uuid NOT NULL REFERENCES artifact(id),
    policy_version text NOT NULL,
    audience text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, source_artifact_id, policy_version, audience)
);

CREATE TABLE task_event (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES research_task(id),
    event_type text NOT NULL,
    actor_id text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX artifact_task_created_idx ON artifact(task_id, created_at);
CREATE INDEX evidence_task_artifact_idx ON evidence_span(task_id, artifact_id);
CREATE INDEX model_run_task_started_idx ON model_run(task_id, started_at);
CREATE INDEX task_event_task_id_idx ON task_event(task_id, id);

CREATE OR REPLACE FUNCTION reject_audit_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'task_event is append-only';
END;
$$;

CREATE TRIGGER task_event_no_update
BEFORE UPDATE OR DELETE ON task_event
FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
