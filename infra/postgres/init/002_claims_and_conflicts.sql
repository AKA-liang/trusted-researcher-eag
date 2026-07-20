CREATE TABLE IF NOT EXISTS claim (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    external_id text NOT NULL,
    statement text NOT NULL,
    status text NOT NULL
        CHECK (status IN ('proposed', 'verified', 'qualified', 'disputed', 'rejected', 'unknown')),
    confidence numeric(4, 3) NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    reasoning text NOT NULL,
    qualifiers jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, external_id)
);

CREATE TABLE IF NOT EXISTS claim_evidence (
    claim_id uuid NOT NULL REFERENCES claim(id),
    evidence_span_id uuid NOT NULL REFERENCES evidence_span(id),
    relation text NOT NULL CHECK (relation IN ('supports', 'refutes', 'qualifies', 'context')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (claim_id, evidence_span_id, relation)
);

CREATE TABLE IF NOT EXISTS conflict (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    topic text NOT NULL,
    status text NOT NULL CHECK (status IN ('open', 'resolved', 'irreducible')),
    resolution text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS conflict_member (
    conflict_id uuid NOT NULL REFERENCES conflict(id),
    claim_id uuid NOT NULL REFERENCES claim(id),
    position text NOT NULL,
    PRIMARY KEY (conflict_id, claim_id)
);

CREATE INDEX IF NOT EXISTS claim_task_idx ON claim(task_id, external_id);
CREATE INDEX IF NOT EXISTS conflict_task_idx ON conflict(task_id, created_at);
