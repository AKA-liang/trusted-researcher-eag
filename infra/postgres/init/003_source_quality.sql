CREATE TABLE IF NOT EXISTS source_document (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    artifact_id uuid REFERENCES artifact(id),
    original_url text NOT NULL,
    normalized_url text NOT NULL,
    registrable_domain text NOT NULL,
    title text NOT NULL DEFAULT '',
    publisher text,
    author text,
    published_at timestamptz,
    updated_at timestamptz,
    access_status text NOT NULL
        CHECK (access_status IN ('discovered_only', 'fetched', 'blocked', 'paywalled', 'robots_denied', 'failed')),
    content_sha256 text CHECK (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$'),
    normalized_text_sha256 text
        CHECK (normalized_text_sha256 IS NULL OR normalized_text_sha256 ~ '^[0-9a-f]{64}$'),
    simhash64 text CHECK (simhash64 IS NULL OR simhash64 ~ '^[0-9a-f]{16}$'),
    minhash_signature jsonb,
    source_type text NOT NULL CHECK (source_type IN (
        'official_product', 'official_policy', 'government', 'regulatory_filing', 'academic',
        'independent_journalism', 'independent_analysis', 'vendor_marketing', 'competitor_content',
        'press_release_syndication', 'seo_aggregator', 'community', 'unknown'
    )),
    evidence_directness text NOT NULL
        CHECK (evidence_directness IN ('primary', 'secondary', 'tertiary', 'lead_only', 'unknown')),
    independence text NOT NULL
        CHECK (independence IN ('first_party', 'independent', 'interested_third_party', 'community', 'unknown')),
    publisher_relationship text NOT NULL CHECK (publisher_relationship IN (
        'subject', 'competitor', 'commercial_vendor', 'media', 'academic', 'government', 'community', 'unknown'
    )),
    timeliness text NOT NULL CHECK (timeliness IN ('current', 'dated', 'stale', 'undated', 'future', 'unknown')),
    conflict_risk text NOT NULL CHECK (conflict_risk IN ('none', 'low', 'medium', 'high', 'unknown')),
    classification_method text NOT NULL CHECK (classification_method IN ('rules', 'model_suggestion', 'human')),
    classification_confidence numeric(4, 3) NOT NULL
        CHECK (classification_confidence >= 0 AND classification_confidence <= 1),
    classification_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    review_status text NOT NULL CHECK (review_status IN ('pending', 'confirmed', 'overridden')),
    needs_review boolean NOT NULL DEFAULT true,
    discovery_metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_record_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, normalized_url),
    UNIQUE (task_id, id)
);

CREATE TABLE IF NOT EXISTS source_cluster (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    cluster_kind text NOT NULL
        CHECK (cluster_kind IN ('exact_content', 'near_duplicate', 'publisher_family', 'independence')),
    cluster_key text NOT NULL,
    representative_source_id uuid,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, cluster_kind, cluster_key),
    UNIQUE (task_id, id),
    FOREIGN KEY (task_id, representative_source_id)
        REFERENCES source_document(task_id, id)
);

CREATE TABLE IF NOT EXISTS source_cluster_member (
    task_id uuid NOT NULL,
    cluster_id uuid NOT NULL,
    source_document_id uuid NOT NULL,
    member_role text NOT NULL CHECK (member_role IN ('representative', 'member', 'upstream')),
    confidence numeric(4, 3) NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (cluster_id, source_document_id),
    FOREIGN KEY (task_id, cluster_id) REFERENCES source_cluster(task_id, id),
    FOREIGN KEY (task_id, source_document_id) REFERENCES source_document(task_id, id)
);

CREATE TABLE IF NOT EXISTS source_relation (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES research_task(id),
    from_source_id uuid NOT NULL,
    to_source_id uuid NOT NULL,
    relation_type text NOT NULL CHECK (relation_type IN (
        'exact_duplicate', 'near_duplicate', 'source_family', 'upstream_source', 'cites', 'canonical_of'
    )),
    confidence numeric(4, 3) NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    method text NOT NULL CHECK (method IN ('rules', 'fingerprint', 'model_suggestion', 'human')),
    reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    review_status text NOT NULL CHECK (review_status IN ('pending', 'confirmed', 'overridden')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, from_source_id, to_source_id, relation_type),
    CHECK (from_source_id <> to_source_id),
    FOREIGN KEY (task_id, from_source_id) REFERENCES source_document(task_id, id),
    FOREIGN KEY (task_id, to_source_id) REFERENCES source_document(task_id, id)
);

CREATE INDEX IF NOT EXISTS source_document_task_domain_idx
    ON source_document(task_id, registrable_domain);
CREATE INDEX IF NOT EXISTS source_document_task_content_idx
    ON source_document(task_id, normalized_text_sha256);
CREATE INDEX IF NOT EXISTS source_cluster_task_kind_idx
    ON source_cluster(task_id, cluster_kind);
CREATE INDEX IF NOT EXISTS source_relation_task_type_idx
    ON source_relation(task_id, relation_type);

COMMENT ON TABLE source_document IS
    'Task-scoped source metadata with separate, explainable quality dimensions; no aggregate quality score.';
COMMENT ON COLUMN source_document.minhash_signature IS
    'Deterministic signature for candidate generation and replay, not an admissible evidence locator.';
