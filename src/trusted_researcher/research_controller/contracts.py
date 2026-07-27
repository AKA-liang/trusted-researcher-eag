"""Strict contracts for the research controller and its audit trail."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
import re
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..acquisition.contracts import SearchVertical, SourceIntent


class QueryIntent(StrEnum):
    SUPPORT = "support"
    COUNTEREVIDENCE = "counterevidence"
    LIMITATION = "limitation"
    CHANGE_HISTORY = "change_history"


class ActionType(StrEnum):
    PLAN = "plan"
    SEARCH = "search"
    FETCH = "fetch"
    EXPAND_NAVIGATION = "expand_navigation"
    PARSE = "parse"
    ASSESS_GAPS = "assess_gaps"
    ASSESS_SOURCES = "assess_sources"
    BUILD_EVIDENCE_PACKET = "build_evidence_packet"
    GENERATE_CLAIMS = "generate_claims"
    VALIDATE_CLAIMS = "validate_claims"
    REPAIR_CLAIMS = "repair_claims"
    REVIEW_COUNTEREVIDENCE = "review_counterevidence"
    MATERIALIZE_TASK_DATABASE = "materialize_task_database"
    ANALYZE_TASK_DATA = "analyze_task_data"
    PUBLISH_REPORT = "publish_report"
    STOP = "stop"


class ActionStatus(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"


class StopOutcome(StrEnum):
    CONTINUE = "continue"
    ACQUISITION_SUFFICIENT = "acquisition_sufficient"
    EXHAUSTED = "exhausted"
    BLOCKED = "blocked"


class GapKind(StrEnum):
    QUERY_NOT_ATTEMPTED = "query_not_attempted"
    NO_DISCOVERY_RESULTS = "no_discovery_results"
    NO_REPLAYABLE_EVIDENCE = "no_replayable_evidence"
    INSUFFICIENT_SOURCE_DIVERSITY = "insufficient_source_diversity"
    COUNTEREVIDENCE_NOT_TESTED = "counterevidence_not_tested"
    LIMITATION_NOT_TESTED = "limitation_not_tested"
    CHANGE_HISTORY_NOT_TESTED = "change_history_not_tested"
    TOPIC_TERMS_NOT_FOUND = "topic_terms_not_found"
    CONNECTOR_UNAVAILABLE = "connector_unavailable"
    FETCH_FAILED = "fetch_failed"
    REQUIRED_SOURCE_ROLE_MISSING = "required_source_role_missing"
    TARGET_EVENT_NOT_FOUND = "target_event_not_found"
    TARGET_EVENT_OFFICIAL_NOT_FOUND = "target_event_official_not_found"
    LATEST_UPDATE_NOT_CHECKED = "latest_update_not_checked"
    LATEST_UPDATE_STALE = "latest_update_stale"
    LATEST_MILESTONE_NOT_FOUND = "latest_milestone_not_found"
    MILESTONE_HYPOTHESIS_NOT_CHECKED = "milestone_hypothesis_not_checked"
    NAVIGATION_LEAD_UNRESOLVED = "navigation_lead_unresolved"
    REQUIRED_DOCUMENT_NOT_ACQUIRED = "required_document_not_acquired"
    LATEST_DOCUMENT_NOT_ACQUIRED = "latest_document_not_acquired"


class ClosureGateStatus(StrEnum):
    NOT_APPLICABLE = "not_applicable"
    PASSED = "passed"
    PENDING = "pending"
    FAILED = "failed"


class BrowserInteractionStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["wait_for", "scroll", "click", "fill_from_env"]
    selector: str | None = Field(default=None, max_length=500)
    environment_variable: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,99}$")
    milliseconds: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def validate_step(self) -> "BrowserInteractionStep":
        if self.action in {"wait_for", "click", "fill_from_env"} and not self.selector:
            raise ValueError(f"{self.action} requires selector")
        if self.action == "fill_from_env" and not self.environment_variable:
            raise ValueError("fill_from_env requires environment_variable")
        return self


class InteractiveBrowserRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: str = Field(min_length=1, max_length=253)
    url_pattern: str = Field(default=".*", min_length=1, max_length=500)
    storage_state_path: str | None = Field(default=None, max_length=1000)
    steps: list[BrowserInteractionStep] = Field(default_factory=list, max_length=10)

    @field_validator("domain")
    @classmethod
    def normalize_domain(cls, value: str) -> str:
        return value.strip().casefold().lstrip(".").rstrip(".")

    @field_validator("url_pattern")
    @classmethod
    def valid_url_pattern(cls, value: str) -> str:
        re.compile(value)
        return value

    @model_validator(mode="after")
    def require_session_or_steps(self) -> "InteractiveBrowserRule":
        if not self.storage_state_path and not self.steps:
            raise ValueError(
                "interactive browser rule requires storage_state_path or at least one step"
            )
        return self


class ResearchRunSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: f"research-{uuid4()}")
    title: str = Field(default="Research Controller validation", min_length=3, max_length=200)
    question: str = Field(min_length=5, max_length=2000)
    as_of: date = Field(default_factory=date.today)
    language: str = Field(default="zh-CN", min_length=2, max_length=20)
    sensitivity: Literal["public", "internal", "confidential", "restricted"] = "public"
    created_by: str = Field(default="local-dev", min_length=1, max_length=100)
    owner_authorized: bool = False
    provider: Literal["deepseek"] = "deepseek"
    model: str = Field(default="deepseek-v4-pro", min_length=1, max_length=100)
    enabled_search_providers: list[Literal["bocha", "brave", "exa", "searxng"]] = Field(
        default_factory=lambda: ["bocha", "brave", "exa", "searxng"]
    )
    minimum_dimensions: int = Field(default=3, ge=2, le=8)
    maximum_dimensions: int = Field(default=6, ge=2, le=8)
    maximum_rounds: int = Field(default=2, ge=1, le=5)
    maximum_queries: int = Field(default=24, ge=4, le=48)
    results_per_provider: int = Field(default=5, ge=1, le=20)
    maximum_fetches: int = Field(default=12, ge=1, le=40)
    maximum_seconds_per_candidate: int = Field(default=120, ge=10, le=600)
    maximum_candidate_idle_seconds: int = Field(default=45, ge=5, le=300)
    maximum_candidate_progress_extensions: int = Field(default=2, ge=0, le=10)
    maximum_acquisition_seconds: int = Field(default=600, ge=30, le=3600)
    maximum_navigation_hops: int = Field(default=2, ge=0, le=5)
    maximum_navigation_leads_per_page: int = Field(default=12, ge=1, le=50)
    maximum_navigation_candidates: int = Field(default=40, ge=1, le=200)
    minimum_navigation_priority: float = Field(default=60.0, ge=0, le=100)
    temporal_target_terms: list[str] = Field(default_factory=list)
    require_latest_update_check: bool = True
    latest_update_max_age_days: int = Field(default=90, ge=1, le=1825)
    interactive_browser_rules: list[InteractiveBrowserRule] = Field(default_factory=list)
    minimum_distinct_domains_per_dimension: int = Field(default=1, ge=1, le=4)
    use_browser_fallback: bool = True
    enable_pdf_ocr: bool = True
    enable_social_discovery: bool = True
    social_source_intent_only: bool = True
    enable_report_closure: bool = True
    report_max_blocks_per_dimension: int = Field(default=12, ge=4, le=30)
    report_max_claims_per_dimension: int = Field(default=3, ge=1, le=6)
    report_claim_repair_attempts: int = Field(default=2, ge=0, le=2)
    report_max_parallel_dimensions: int = Field(default=3, ge=0, le=8)
    report_progress_heartbeat_seconds: int = Field(default=15, ge=5, le=120)
    minimum_saturation_rounds: int = Field(default=2, ge=1, le=5)
    subject_entities: list[str] = Field(default_factory=list)
    subject_domains: list[str] = Field(default_factory=list)
    required_document_identity_terms: list[str] = Field(default_factory=list)
    competitor_domains: list[str] = Field(default_factory=list)
    independent_media_domains: list[str] = Field(default_factory=list)
    seo_aggregator_domains: list[str] = Field(default_factory=list)

    @field_validator(
        "title",
        "question",
        "language",
        "created_by",
        "model",
    )
    @classmethod
    def reject_irrecoverably_corrupted_text(cls, value: str) -> str:
        if "\ufffd" in value:
            raise ValueError(
                "text contains the Unicode replacement character U+FFFD; "
                "the original input was decoded with the wrong character encoding"
            )
        return value

    @field_validator("enabled_search_providers")
    @classmethod
    def unique_providers(cls, values: list[str]) -> list[str]:
        unique = list(dict.fromkeys(values))
        if not unique:
            raise ValueError("at least one search provider must be enabled")
        return unique

    @field_validator("subject_entities")
    @classmethod
    def normalize_subject_entities(cls, values: list[str]) -> list[str]:
        if any("\ufffd" in value for value in values):
            raise ValueError("subject_entities contain U+FFFD and cannot be researched reliably")
        return list(dict.fromkeys(" ".join(value.split()) for value in values if value.strip()))

    @field_validator(
        "subject_domains",
        "competitor_domains",
        "independent_media_domains",
        "seo_aggregator_domains",
    )
    @classmethod
    def normalize_report_domains(cls, values: list[str]) -> list[str]:
        return sorted({value.strip().lower().lstrip(".").rstrip(".") for value in values if value.strip()})

    @field_validator("temporal_target_terms")
    @classmethod
    def normalize_temporal_terms(cls, values: list[str]) -> list[str]:
        if any("\ufffd" in value for value in values):
            raise ValueError(
                "temporal_target_terms contain U+FFFD and cannot be researched reliably"
            )
        return list(dict.fromkeys(" ".join(value.split()) for value in values if value.strip()))

    @field_validator("required_document_identity_terms")
    @classmethod
    def normalize_document_identity_terms(cls, values: list[str]) -> list[str]:
        if any("\ufffd" in value for value in values):
            raise ValueError(
                "required_document_identity_terms contain U+FFFD and cannot be matched reliably"
            )
        return list(dict.fromkeys(" ".join(value.split()) for value in values if value.strip()))

    @model_validator(mode="after")
    def validate_limits(self) -> "ResearchRunSpec":
        if self.minimum_dimensions > self.maximum_dimensions:
            raise ValueError("minimum_dimensions cannot exceed maximum_dimensions")
        if self.maximum_queries < self.minimum_dimensions * len(QueryIntent):
            raise ValueError("maximum_queries must allow all required query intents per minimum dimension")
        if self.interactive_browser_rules and not self.owner_authorized:
            raise ValueError("interactive browser rules require owner_authorized=true")
        if self.maximum_candidate_idle_seconds > self.maximum_seconds_per_candidate:
            raise ValueError(
                "maximum_candidate_idle_seconds cannot exceed maximum_seconds_per_candidate"
            )
        return self


class PlannedQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^Q\d{3}$")
    dimension_id: str = Field(pattern=r"^D\d{2}$")
    intent: QueryIntent
    text: str = Field(min_length=3, max_length=400)
    language: str | None = Field(
        default=None,
        min_length=2,
        max_length=35,
        pattern=r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$",
    )
    source_intent: SourceIntent = SourceIntent.GENERAL
    search_vertical: SearchVertical = SearchVertical.WEB
    include_domains: list[str] = Field(default_factory=list)
    exclude_domains: list[str] = Field(default_factory=list)
    temporal_role: Literal["none", "target_event", "latest_update"] = "none"

    @field_validator("text")
    @classmethod
    def one_line_query(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("query text cannot be blank")
        return normalized


class ResearchDimension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^D\d{2}$")
    label: str = Field(min_length=2, max_length=100)
    research_goal: str = Field(min_length=8, max_length=500)
    keywords: list[str] = Field(min_length=2, max_length=12)
    required_source_roles: list[str] = Field(min_length=1, max_length=8)
    importance: Literal["critical", "high", "medium"]
    queries: list[PlannedQuery] = Field(min_length=4, max_length=8)

    @field_validator("keywords", "required_source_roles")
    @classmethod
    def unique_nonblank_strings(cls, values: list[str]) -> list[str]:
        unique = list(dict.fromkeys(" ".join(item.split()) for item in values if item.strip()))
        if not unique:
            raise ValueError("list must contain nonblank unique values")
        return unique

    @model_validator(mode="after")
    def require_query_intents(self) -> "ResearchDimension":
        intents = {query.intent for query in self.queries}
        missing = set(QueryIntent) - intents
        if missing:
            raise ValueError(f"dimension is missing query intents: {sorted(item.value for item in missing)}")
        if any(query.dimension_id != self.id for query in self.queries):
            raise ValueError("query dimension_id must match its parent dimension")
        return self


class ResearchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    plan_id: UUID = Field(default_factory=uuid4)
    question: str
    as_of: date
    language: str
    dimensions: list[ResearchDimension] = Field(min_length=2, max_length=8)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    planner_provider: str
    planner_model: str

    @model_validator(mode="after")
    def validate_plan_identity(self) -> "ResearchPlan":
        dimension_ids = [dimension.id for dimension in self.dimensions]
        if len(dimension_ids) != len(set(dimension_ids)):
            raise ValueError("dimension IDs must be unique")
        queries = [query for dimension in self.dimensions for query in dimension.queries]
        query_ids = [query.id for query in queries]
        query_texts = [query.text.casefold() for query in queries]
        if len(query_ids) != len(set(query_ids)):
            raise ValueError("query IDs must be unique")
        if len(query_texts) != len(set(query_texts)):
            raise ValueError("query texts must be unique")
        return self

    @property
    def queries(self) -> list[PlannedQuery]:
        return [query for dimension in self.dimensions for query in dimension.queries]


class ResearchAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sequence: int = Field(ge=1)
    action_type: ActionType
    status: ActionStatus
    round_number: int = Field(ge=0)
    dimension_id: str | None = None
    query_id: str | None = None
    target_url: str | None = None
    input_artifact_ids: list[UUID] = Field(default_factory=list)
    output_artifact_ids: list[UUID] = Field(default_factory=list)
    error_code: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None


class QueryAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_number: int = Field(ge=1)
    query_id: str
    provider: str
    status: Literal["succeeded", "failed", "unavailable", "deduplicated"]
    candidate_count: int = Field(default=0, ge=0)
    artifact_id: UUID | None = None
    request_id: str | None = None
    elapsed_ms: float | None = Field(default=None, ge=0)
    error_code: str | None = None
    status_code: int | None = None
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class ProviderRuntimeHealth(BaseModel):
    """Per-run provider stability rather than a misleading binary availability flag."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    state: Literal["healthy", "degraded", "unavailable"]
    attempt_count: int = Field(ge=0)
    succeeded_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    zero_candidate_count: int = Field(ge=0)
    success_rate: float = Field(ge=0, le=1)
    error_codes: dict[str, int] = Field(default_factory=dict)


class EvidenceSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requested_url: str
    final_url: str | None = None
    registrable_domain: str
    query_ids: list[str]
    dimension_ids: list[str]
    intents: list[QueryIntent]
    status: Literal["fetched", "discovery_only", "failed", "blocked", "unsupported"]
    content_type: str | None = None
    render_mode: str | None = None
    raw_artifact_id: UUID | None = None
    parsed_blocks_artifact_id: UUID | None = None
    replayable_block_count: int = Field(default=0, ge=0)
    error_code: str | None = None
    error: str | None = None
    navigation_hop: int = Field(default=0, ge=0)
    discovered_from_urls: list[str] = Field(default_factory=list)
    navigation_relations: list[str] = Field(default_factory=list)
    discovery_methods: list[str] = Field(default_factory=list)
    canonical_url: str | None = None
    published_at: str | None = None
    updated_at: str | None = None
    temporal_target_hits: list[str] = Field(default_factory=list)
    document_year: int | None = Field(default=None, ge=1900, le=2200)
    document_identity_label: str | None = None
    media_metadata: dict[str, Any] = Field(default_factory=dict)
    language_metadata: dict[str, Any] = Field(default_factory=dict)


class NavigationLead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    from_url: str
    hop: int = Field(ge=1)
    anchor_text: str = ""
    relation: str
    resource_type: str
    recommended_route: str
    priority: float = Field(ge=0, le=100)
    reasons: list[str] = Field(default_factory=list)
    dimension_ids: list[str] = Field(default_factory=list)
    query_ids: list[str] = Field(default_factory=list)
    intents: list[QueryIntent] = Field(default_factory=list)
    topic_keywords: list[str] = Field(default_factory=list)
    document_equivalence_key: str | None = None
    document_year: int | None = Field(default=None, ge=1900, le=2200)
    selected_for_fetch: bool = False
    fetch_status: str | None = None
    link_text_is_evidence: Literal[False] = False


class TemporalAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_terms: list[str] = Field(default_factory=list)
    target_number: int | None = Field(default=None, ge=0)
    unit: str | None = None
    target_query_attempted: bool = False
    target_event_found: bool = False
    official_target_event_required: bool = False
    target_event_official_found: bool = False
    latest_update_query_attempted: bool = False
    latest_update_required: bool = False
    latest_update_checked: bool = False
    latest_update_fresh: bool = False
    latest_evidence_dates: list[str] = Field(default_factory=list)
    latest_required_dimension_ids: list[str] = Field(default_factory=list)
    latest_checked_dimension_ids: list[str] = Field(default_factory=list)
    latest_fresh_dimension_ids: list[str] = Field(default_factory=list)
    latest_missing_dimension_ids: list[str] = Field(default_factory=list)
    latest_evidence_dates_by_dimension: dict[str, list[str]] = Field(default_factory=dict)
    freshness_window_days: int = Field(default=90, ge=1)
    newer_event_required: bool = False
    hypothesized_milestones: list[int] = Field(default_factory=list)
    observed_milestones: list[int] = Field(default_factory=list)
    checked_milestone_hypotheses: list[int] = Field(default_factory=list)
    unconfirmed_milestone_hypotheses: list[int] = Field(default_factory=list)
    unchecked_milestone_hypotheses: list[int] = Field(default_factory=list)
    newer_milestones: list[int] = Field(default_factory=list)
    policy: str = "target_event_and_latest_update_are_separate_obligations"


class DocumentIdentityAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required_document_type: str | None = None
    explicitly_required_year: int | None = Field(default=None, ge=1900, le=2200)
    latest_offered_year: int | None = Field(default=None, ge=1900, le=2200)
    acquired_matching_urls: list[str] = Field(default_factory=list)
    acquired_matching_years: list[int] = Field(default_factory=list)
    future_reference_years: list[int] = Field(default_factory=list)
    forward_looking_years: list[int] = Field(default_factory=list)
    rejected_mismatched_urls: list[str] = Field(default_factory=list)
    required_document_acquired: bool = True
    latest_document_acquired: bool = True


class ResearchGap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension_id: str
    kind: GapKind
    reason: str
    blocking: bool = True
    suggested_query_intents: list[QueryIntent] = Field(default_factory=list)


class DimensionCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension_id: str
    attempted_intents: list[QueryIntent]
    successful_query_intents: list[QueryIntent]
    discovered_candidate_count: int = Field(ge=0)
    replayable_source_count: int = Field(ge=0)
    replayable_block_count: int = Field(ge=0)
    distinct_domains: list[str]
    keyword_hits: list[str]
    gaps: list[ResearchGap]

    @property
    def ready_for_claims(self) -> bool:
        required = {QueryIntent.SUPPORT, QueryIntent.COUNTEREVIDENCE, QueryIntent.LIMITATION}
        return (
            self.replayable_source_count > 0
            and required.issubset(set(self.attempted_intents))
            and not any(gap.blocking for gap in self.gaps)
        )


class ClosureGate(BaseModel):
    """One evidence-closure obligation with explicit applicability."""

    model_config = ConfigDict(extra="forbid")

    id: Literal[
        "target_original",
        "primary_sources",
        "independent_corroboration",
        "adversarial_checks",
        "specified_event_and_latest",
        "navigation_and_documents",
        "key_conflicts",
        "marginal_information_gain",
    ]
    label: str
    status: ClosureGateStatus
    reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        return self.status in {ClosureGateStatus.PENDING, ClosureGateStatus.FAILED}


class ResearchRoundProgress(BaseModel):
    """Topic-agnostic information-gain record used by the saturation gate."""

    model_config = ConfigDict(extra="forbid")

    round_number: int = Field(ge=1)
    newly_replayable_sources: int = Field(default=0, ge=0)
    new_distinct_domains: int = Field(default=0, ge=0)
    new_dimension_intent_pairs: int = Field(default=0, ge=0)
    new_high_value_navigation_leads: int = Field(default=0, ge=0)
    material_obligations_resolved: list[str] = Field(default_factory=list)
    remaining_candidate_count: int = Field(default=0, ge=0)

    @property
    def material_gain_score(self) -> int:
        return (
            self.new_distinct_domains
            + self.new_dimension_intent_pairs
            + self.new_high_value_navigation_leads
            + len(self.material_obligations_resolved)
        )


class DynamicStopAudit(BaseModel):
    """All applicable conditions that must close before acquisition can stop."""

    model_config = ConfigDict(extra="forbid")

    round_number: int = Field(ge=1)
    gates: list[ClosureGate] = Field(min_length=8, max_length=8)
    round_progress: list[ResearchRoundProgress] = Field(default_factory=list)
    blocking_gate_ids: list[str] = Field(default_factory=list)
    all_applicable_gates_passed: bool = False
    policy: str = (
        "gates_activate_from_the_question_plan_or_acquired_evidence_not_from_assumed_milestones"
    )

    @model_validator(mode="after")
    def derive_summary(self) -> "DynamicStopAudit":
        expected = {
            "target_original",
            "primary_sources",
            "independent_corroboration",
            "adversarial_checks",
            "specified_event_and_latest",
            "navigation_and_documents",
            "key_conflicts",
            "marginal_information_gain",
        }
        ids = [gate.id for gate in self.gates]
        if set(ids) != expected or len(ids) != len(expected):
            raise ValueError("dynamic stop audit must contain each closure gate exactly once")
        self.blocking_gate_ids = [gate.id for gate in self.gates if gate.blocking]
        self.all_applicable_gates_passed = not self.blocking_gate_ids
        return self


class StopDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: StopOutcome
    round_number: int = Field(ge=0)
    reasons: list[str] = Field(min_length=1)
    unresolved_gaps: list[ResearchGap] = Field(default_factory=list)
    newly_replayable_sources: int = Field(default=0, ge=0)
    total_replayable_sources: int = Field(default=0, ge=0)
    closure_audit: DynamicStopAudit | None = None


class ResearchRunReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    task_id: UUID
    spec_id: str
    question: str
    plan_artifact_id: UUID
    plan: ResearchPlan
    configured_providers: list[str]
    unavailable_providers: list[str]
    provider_health: list[ProviderRuntimeHealth] = Field(default_factory=list)
    actions: list[ResearchAction]
    query_attempts: list[QueryAttempt]
    evidence_sources: list[EvidenceSource]
    dimension_coverage: list[DimensionCoverage]
    stop_decision: StopDecision
    report_artifact_id: UUID | None = None
    report_status: Literal[
        "not_requested", "verified", "draft_with_gaps", "blocked_no_verified_claims"
    ] = "not_requested"
    report_closure_artifact_id: UUID | None = None
    final_report_json_artifact_id: UUID | None = None
    final_report_markdown_artifact_id: UUID | None = None
    knowledge_wiki_artifact_id: UUID | None = None
    knowledge_wiki_markdown_artifact_id: UUID | None = None
    knowledge_wiki_index_artifact_id: UUID | None = None
    task_data_catalog_artifact_id: UUID | None = None
    task_analysis_plan_artifact_id: UUID | None = None
    task_analysis_result_artifact_ids: list[UUID] = Field(default_factory=list)
    task_analysis_status: Literal[
        "not_run", "completed", "completed_with_gaps", "failed"
    ] = "not_run"
    accepted_claim_count: int = Field(default=0, ge=0)
    rejected_claim_count: int = Field(default=0, ge=0)
    navigation_leads: list[NavigationLead] = Field(default_factory=list)
    temporal_audit: TemporalAudit = Field(default_factory=TemporalAudit)
    document_identity_audit: DocumentIdentityAudit = Field(default_factory=DocumentIdentityAudit)
    dynamic_stop_audit: DynamicStopAudit | None = None
    limitations: list[str] = Field(default_factory=list)
