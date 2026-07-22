"""Deterministic coverage, gap, and stopping gates for controller rounds."""

from __future__ import annotations

from collections import defaultdict

from .contracts import (
    ClosureGate,
    ClosureGateStatus,
    DimensionCoverage,
    DocumentIdentityAudit,
    DynamicStopAudit,
    EvidenceSource,
    GapKind,
    QueryAttempt,
    QueryIntent,
    ResearchGap,
    ResearchPlan,
    ResearchRoundProgress,
    ResearchRunSpec,
    StopDecision,
    StopOutcome,
    TemporalAudit,
)


def _domain_matches(domain: str, roots: set[str]) -> bool:
    return any(domain == root or domain.endswith(f".{root}") for root in roots)


def build_dynamic_stop_audit(
    *,
    round_number: int,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    coverage: list[DimensionCoverage],
    evidence_sources: list[EvidenceSource],
    temporal_audit: TemporalAudit,
    document_identity_audit: DocumentIdentityAudit,
    pending_high_value_navigation_count: int,
    remaining_candidate_count: int,
    round_progress: list[ResearchRoundProgress],
    previous_audit: DynamicStopAudit | None = None,
    registered_conflicts: list[dict[str, object]] | None = None,
) -> DynamicStopAudit:
    """Build applicability-aware closure gates without inventing intermediate facts.

    Event, document, and navigation obligations activate only when the question,
    plan, or an acquired first-hop document establishes them.  Search-result
    snippets and hypothetical milestones never activate a gate by themselves.
    """

    blocking_kinds = {
        gap.kind
        for item in coverage
        for gap in item.gaps
        if gap.blocking
    }
    target_blockers = {
        GapKind.NO_REPLAYABLE_EVIDENCE,
        GapKind.TOPIC_TERMS_NOT_FOUND,
        GapKind.TARGET_EVENT_NOT_FOUND,
        GapKind.TARGET_EVENT_OFFICIAL_NOT_FOUND,
        GapKind.REQUIRED_DOCUMENT_NOT_ACQUIRED,
    }
    missing_raw_dimensions = sorted(
        dimension.id
        for dimension in plan.dimensions
        if not any(
            source.status == "fetched"
            and source.replayable_block_count > 0
            and source.raw_artifact_id is not None
            and dimension.id in source.dimension_ids
            for source in evidence_sources
        )
    )
    target_passed = not bool(blocking_kinds & target_blockers) and not missing_raw_dimensions
    target_gate = ClosureGate(
        id="target_original",
        label="目标事实完整原文",
        status=ClosureGateStatus.PASSED if target_passed else ClosureGateStatus.FAILED,
        reason=(
            "the requested fact/document is present in fetched replayable full text"
            if target_passed
            else "the requested fact/document is not yet established by replayable full text"
        ),
        evidence={
            "temporal_target_active": bool(temporal_audit.target_terms),
            "target_event_found": temporal_audit.target_event_found,
            "required_document_type": document_identity_audit.required_document_type,
            "required_document_acquired": document_identity_audit.required_document_acquired,
            "missing_immutable_raw_dimensions": missing_raw_dimensions,
        },
    )

    query_by_id = {query.id: query for query in plan.queries}
    replayable = [
        source
        for source in evidence_sources
        if source.status == "fetched" and source.replayable_block_count > 0
    ]
    official_dimensions: list[str] = []
    missing_primary: list[str] = []
    subject_domains = set(spec.subject_domains)
    for dimension in plan.dimensions:
        roles = " ".join(dimension.required_source_roles).casefold()
        official_required = bool(subject_domains) or any(
            token in roles for token in ("official", "primary", "官方", "一手")
        )
        if not official_required:
            continue
        official_dimensions.append(dimension.id)
        dimension_sources = [source for source in replayable if dimension.id in source.dimension_ids]
        if subject_domains:
            present = any(
                _domain_matches(source.registrable_domain, subject_domains)
                for source in dimension_sources
            )
        else:
            present = any(
                any(
                    query_by_id.get(query_id) is not None
                    and query_by_id[query_id].source_intent.value == "official"
                    for query_id in source.query_ids
                )
                for source in dimension_sources
            )
        if not present:
            missing_primary.append(dimension.id)
    if official_dimensions:
        primary_gate = ClosureGate(
            id="primary_sources",
            label="官方或一手资料覆盖",
            status=(ClosureGateStatus.PASSED if not missing_primary else ClosureGateStatus.FAILED),
            reason=(
                "all dimensions requiring a primary source have replayable primary-path evidence"
                if not missing_primary
                else f"primary evidence is missing for dimensions: {missing_primary}"
            ),
            evidence={
                "applicable_dimensions": official_dimensions,
                "missing_dimensions": missing_primary,
                "configured_subject_domains": sorted(subject_domains),
                "fallback_when_domains_unknown": "successful_official_query_path",
            },
        )
    else:
        primary_gate = ClosureGate(
            id="primary_sources",
            label="官方或一手资料覆盖",
            status=ClosureGateStatus.NOT_APPLICABLE,
            reason="the plan does not require an identifiable official or primary source role",
        )

    seo_domains = set(spec.seo_aggregator_domains)
    corroboration_missing: list[str] = []
    corroboration_domains: dict[str, list[str]] = {}
    for dimension in plan.dimensions:
        domains = sorted(
            {
                source.registrable_domain
                for source in replayable
                if dimension.id in source.dimension_ids
                and not _domain_matches(source.registrable_domain, seo_domains)
            }
        )
        corroboration_domains[dimension.id] = domains
        if subject_domains:
            has_primary = any(_domain_matches(domain, subject_domains) for domain in domains)
            has_independent = any(not _domain_matches(domain, subject_domains) for domain in domains)
            corroborated = has_primary and has_independent
        else:
            corroborated = len(domains) >= 2
        if not corroborated:
            corroboration_missing.append(dimension.id)
    corroboration_gate = ClosureGate(
        id="independent_corroboration",
        label="独立来源交叉验证",
        status=(
            ClosureGateStatus.PASSED
            if not corroboration_missing
            else ClosureGateStatus.FAILED
        ),
        reason=(
            "each planned dimension has an independent non-aggregator corroborating domain"
            if not corroboration_missing
            else f"independent corroboration is missing for dimensions: {corroboration_missing}"
        ),
        evidence={
            "domains_by_dimension": corroboration_domains,
            "excluded_seo_aggregators": sorted(seo_domains),
        },
    )

    adversarial_blockers = {
        GapKind.COUNTEREVIDENCE_NOT_TESTED,
        GapKind.LIMITATION_NOT_TESTED,
        GapKind.CHANGE_HISTORY_NOT_TESTED,
        GapKind.QUERY_NOT_ATTEMPTED,
    }
    unresolved_adversarial = sorted(
        kind.value for kind in blocking_kinds & adversarial_blockers
    )
    adversarial_passed = not unresolved_adversarial
    adversarial_gate = ClosureGate(
        id="adversarial_checks",
        label="反证、限制与变更历史",
        status=(ClosureGateStatus.PASSED if adversarial_passed else ClosureGateStatus.FAILED),
        reason=(
            "counterevidence, limitation, and change-history paths produced replayable evidence"
            if adversarial_passed
            else f"adversarial acquisition paths remain open: {unresolved_adversarial}"
        ),
        evidence={"unresolved_gap_kinds": unresolved_adversarial},
    )

    target_event_active = bool(temporal_audit.target_terms)
    latest_active = temporal_audit.latest_update_required
    temporal_active = target_event_active or latest_active
    temporal_passed = (
        (not target_event_active or temporal_audit.target_event_found)
        and (
            not target_event_active
            or
            not temporal_audit.official_target_event_required
            or temporal_audit.target_event_official_found
        )
        and (
            not latest_active
            or (
                temporal_audit.latest_update_checked
                and temporal_audit.latest_update_fresh
                and (
                    not temporal_audit.newer_event_required
                    or bool(temporal_audit.newer_milestones)
                )
            )
        )
        and not temporal_audit.unchecked_milestone_hypotheses
    )
    temporal_gate = ClosureGate(
        id="specified_event_and_latest",
        label="指定事件与最新进展",
        status=(
            ClosureGateStatus.PASSED
            if temporal_active and temporal_passed
            else ClosureGateStatus.FAILED
            if temporal_active
            else ClosureGateStatus.NOT_APPLICABLE
        ),
        reason=(
            "all applicable specified-event and latest-state obligations are verified"
            if temporal_active and temporal_passed
            else "the specified event/latest-state obligation remains unresolved"
            if temporal_active
            else "the question does not establish an event or latest-state obligation"
        ),
        evidence=temporal_audit.model_dump(mode="json"),
    )

    document_active = bool(document_identity_audit.required_document_type)
    navigation_active = document_active or pending_high_value_navigation_count > 0
    navigation_passed = (
        pending_high_value_navigation_count == 0
        and (
            not document_active
            or (
                document_identity_audit.required_document_acquired
                and document_identity_audit.latest_document_acquired
            )
        )
    )
    navigation_gate = ClosureGate(
        id="navigation_and_documents",
        label="二跳链接、PDF 与版本页追踪",
        status=(
            ClosureGateStatus.PASSED
            if navigation_active and navigation_passed
            else ClosureGateStatus.FAILED
            if navigation_active
            else ClosureGateStatus.NOT_APPLICABLE
        ),
        reason=(
            "all evidence-established high-value navigation/document obligations are resolved"
            if navigation_active and navigation_passed
            else "evidence-established high-value navigation/document leads remain unresolved"
            if navigation_active
            else "no acquired page or question established a high-value document/navigation obligation"
        ),
        evidence={
            "pending_high_value_navigation_count": pending_high_value_navigation_count,
            "document_identity_audit": document_identity_audit.model_dump(mode="json"),
            "activation_policy": "question_or_acquired_link_only",
        },
    )

    conflicts = registered_conflicts or []
    unresolved_conflicts = [
        item for item in conflicts if str(item.get("status", "open")) != "resolved"
    ]
    if unresolved_conflicts:
        conflict_status = ClosureGateStatus.FAILED
        conflict_reason = f"{len(unresolved_conflicts)} registered key conflict(s) remain unresolved"
    elif conflicts:
        conflict_status = ClosureGateStatus.PASSED
        conflict_reason = "all registered key conflicts have an explicit resolution record"
    elif adversarial_passed:
        conflict_status = ClosureGateStatus.NOT_APPLICABLE
        conflict_reason = (
            "no key conflict has been identified for resolution after adversarial acquisition; "
            "this is not a claim that undiscovered conflicts do not exist"
        )
    else:
        conflict_status = ClosureGateStatus.PENDING
        conflict_reason = "conflict resolution cannot be assessed before adversarial source checks complete"
    conflict_gate = ClosureGate(
        id="key_conflicts",
        label="关键冲突解决",
        status=conflict_status,
        reason=conflict_reason,
        evidence={
            "registered_conflict_count": len(conflicts),
            "unresolved_conflict_count": len(unresolved_conflicts),
            "no_conflict_claim_policy": "bounded_to_current_acquisition_not_universal_absence",
        },
    )

    core_gates = [
        target_gate,
        primary_gate,
        corroboration_gate,
        adversarial_gate,
        temporal_gate,
        navigation_gate,
        conflict_gate,
    ]
    previous_blocking = (
        set(previous_audit.blocking_gate_ids) - {"marginal_information_gain"}
        if previous_audit
        else set()
    )
    current_blocking = {gate.id for gate in core_gates if gate.blocking}
    if round_progress and previous_audit:
        resolved_now = sorted(previous_blocking - current_blocking)
        round_progress[-1].material_obligations_resolved = sorted(
            set(round_progress[-1].material_obligations_resolved) | set(resolved_now)
        )
    last_progress = round_progress[-1] if round_progress else None
    frontier_exhausted = remaining_candidate_count == 0
    saturation_observed = bool(
        frontier_exhausted
        or (
            last_progress is not None
            and round_number >= spec.minimum_saturation_rounds
            and last_progress.new_dimension_intent_pairs == 0
            and last_progress.new_high_value_navigation_leads == 0
            and not last_progress.material_obligations_resolved
        )
    )
    marginal_gate = ClosureGate(
        id="marginal_information_gain",
        label="边际信息增量降低",
        status=(
            ClosureGateStatus.PASSED
            if saturation_observed
            else ClosureGateStatus.PENDING
        ),
        reason=(
            "candidate frontier is exhausted"
            if frontier_exhausted
            else "a confirmation round added no new obligation, intent coverage, or high-value lead"
            if saturation_observed
            else "another bounded round is required to demonstrate diminishing information gain"
        ),
        evidence={
            "minimum_saturation_rounds": spec.minimum_saturation_rounds,
            "remaining_candidate_count": remaining_candidate_count,
            "latest_round_progress": (
                last_progress.model_dump(mode="json") if last_progress else None
            ),
        },
    )
    return DynamicStopAudit(
        round_number=round_number,
        gates=[*core_gates, marginal_gate],
        round_progress=round_progress,
    )


def assess_coverage(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    query_attempts: list[QueryAttempt],
    evidence_sources: list[EvidenceSource],
    candidate_urls_by_dimension: dict[str, set[str]],
    block_texts_by_url: dict[str, list[str]],
    temporal_audit: TemporalAudit | None = None,
    document_identity_audit: DocumentIdentityAudit | None = None,
    pending_navigation_by_dimension: dict[str, int] | None = None,
) -> list[DimensionCoverage]:
    query_by_id = {query.id: query for query in plan.queries}
    attempts_by_dimension: dict[str, list[QueryAttempt]] = defaultdict(list)
    for attempt in query_attempts:
        query = query_by_id.get(attempt.query_id)
        if query is not None:
            attempts_by_dimension[query.dimension_id].append(attempt)

    coverage: list[DimensionCoverage] = []
    pending_navigation_by_dimension = pending_navigation_by_dimension or {}
    for dimension in plan.dimensions:
        attempts = attempts_by_dimension[dimension.id]
        attempted_intents = sorted(
            {
                query_by_id[item.query_id].intent
                for item in attempts
                if item.status in {"succeeded", "failed"}
            },
            key=lambda item: item.value,
        )
        successful_intents = sorted(
            {
                query_by_id[item.query_id].intent
                for item in attempts
                if item.status == "succeeded"
            },
            key=lambda item: item.value,
        )
        sources = [
            source
            for source in evidence_sources
            if dimension.id in source.dimension_ids
            and source.status == "fetched"
            and source.replayable_block_count > 0
        ]
        distinct_domains = sorted({source.registrable_domain for source in sources})
        source_intents = {intent for source in sources for intent in source.intents}
        combined_text = "\n".join(
            text.casefold()
            for source in sources
            for text in block_texts_by_url.get(source.requested_url, [])
        )
        keyword_hits = sorted(
            {keyword for keyword in dimension.keywords if keyword.casefold() in combined_text}
        )
        generic_keywords = {
            "annual report", "report", "pdf", "official", "financial", "document", "download",
            "\u5e74\u62a5", "\u5e74\u5ea6\u62a5\u544a", "\u62a5\u544a", "\u5b98\u65b9", "\u8d22\u52a1", "\u6587\u6863", "\u4e0b\u8f7d",
        }
        specific_keywords = {
            keyword
            for keyword in dimension.keywords
            if keyword.casefold() not in generic_keywords
            and len("".join(keyword.split())) >= 3
        }
        specific_keyword_hits = specific_keywords & set(keyword_hits)
        gaps: list[ResearchGap] = []

        for intent in QueryIntent:
            if intent not in attempted_intents:
                gaps.append(
                    ResearchGap(
                        dimension_id=dimension.id,
                        kind=GapKind.QUERY_NOT_ATTEMPTED,
                        reason=f"{intent.value} query was not attempted by any provider",
                        suggested_query_intents=[intent],
                    )
                )
        if not candidate_urls_by_dimension.get(dimension.id):
            gaps.append(
                ResearchGap(
                    dimension_id=dimension.id,
                    kind=GapKind.NO_DISCOVERY_RESULTS,
                    reason="search completed without a normalized candidate URL for this dimension",
                    suggested_query_intents=list(QueryIntent),
                )
            )
        if not sources:
            gaps.append(
                ResearchGap(
                    dimension_id=dimension.id,
                    kind=GapKind.NO_REPLAYABLE_EVIDENCE,
                    reason="no fetched source produced immutable replayable blocks",
                    suggested_query_intents=[QueryIntent.SUPPORT, QueryIntent.COUNTEREVIDENCE],
                )
            )
        elif len(distinct_domains) < spec.minimum_distinct_domains_per_dimension:
            gaps.append(
                ResearchGap(
                    dimension_id=dimension.id,
                    kind=GapKind.INSUFFICIENT_SOURCE_DIVERSITY,
                    reason=(
                        f"only {len(distinct_domains)} distinct replayable domains; "
                        f"minimum is {spec.minimum_distinct_domains_per_dimension}"
                    ),
                    suggested_query_intents=[QueryIntent.SUPPORT, QueryIntent.COUNTEREVIDENCE],
                )
            )
        if sources and (not keyword_hits or (specific_keywords and not specific_keyword_hits)):
            gaps.append(
                ResearchGap(
                    dimension_id=dimension.id,
                    kind=GapKind.TOPIC_TERMS_NOT_FOUND,
                    reason=(
                        "fetched full text lacks a discriminative entity/topic term; generic "
                        "document words alone cannot establish subject identity"
                        if specific_keywords
                        else "fetched full text contains none of the planner's dimension keywords"
                    ),
                    suggested_query_intents=[QueryIntent.SUPPORT],
                )
            )
        expected_subject_domains = set(spec.subject_domains) | {
            domain
            for query in dimension.queries
            if query.source_intent.value == "official"
            for domain in query.include_domains
        }
        required_roles = " ".join(dimension.required_source_roles).casefold()
        requires_official = any(
            marker in required_roles
            for marker in ("official", "primary", "官方", "一手")
        )
        has_official = any(
            any(
                source.registrable_domain == domain
                or source.registrable_domain.endswith(f".{domain}")
                for domain in expected_subject_domains
            )
            for source in sources
        )
        if requires_official and expected_subject_domains and not has_official:
            gaps.append(
                ResearchGap(
                    dimension_id=dimension.id,
                    kind=GapKind.REQUIRED_SOURCE_ROLE_MISSING,
                    reason=(
                        "required official/primary source role has no replayable source from "
                        f"the configured subject domains: {sorted(expected_subject_domains)}"
                    ),
                    suggested_query_intents=[QueryIntent.SUPPORT],
                )
            )
        required_intents = {
            QueryIntent.COUNTEREVIDENCE: GapKind.COUNTEREVIDENCE_NOT_TESTED,
            QueryIntent.LIMITATION: GapKind.LIMITATION_NOT_TESTED,
            QueryIntent.CHANGE_HISTORY: GapKind.CHANGE_HISTORY_NOT_TESTED,
        }
        for intent, kind in required_intents.items():
            if intent not in source_intents:
                gaps.append(
                    ResearchGap(
                        dimension_id=dimension.id,
                        kind=kind,
                        reason=f"no replayable source selected through the {intent.value} search path",
                        suggested_query_intents=[intent],
                    )
                )
        pending_navigation = pending_navigation_by_dimension.get(dimension.id, 0)
        if pending_navigation:
            gaps.append(
                ResearchGap(
                    dimension_id=dimension.id,
                    kind=GapKind.NAVIGATION_LEAD_UNRESOLVED,
                    reason=(
                        f"{pending_navigation} high-value canonical, target-event, annual-report, "
                        "or document-download lead(s) still require guarded acquisition"
                    ),
                    suggested_query_intents=[QueryIntent.SUPPORT, QueryIntent.CHANGE_HISTORY],
                )
            )
        if dimension.id == plan.dimensions[0].id and temporal_audit:
            if temporal_audit.target_terms:
                if not temporal_audit.target_event_found:
                    gaps.append(
                        ResearchGap(
                            dimension_id=dimension.id,
                            kind=GapKind.TARGET_EVENT_NOT_FOUND,
                            reason=(
                                "the requested exact event was not found in replayable full text: "
                                f"{temporal_audit.target_terms}"
                            ),
                            suggested_query_intents=[QueryIntent.SUPPORT],
                        )
                    )
                elif (
                    temporal_audit.official_target_event_required
                    and not temporal_audit.target_event_official_found
                ):
                    gaps.append(
                        ResearchGap(
                            dimension_id=dimension.id,
                            kind=GapKind.TARGET_EVENT_OFFICIAL_NOT_FOUND,
                            reason=(
                                "the exact target event is present only in non-official or "
                                "unqualified full text; the requested official original has not "
                                "been acquired from a configured subject domain"
                            ),
                            suggested_query_intents=[QueryIntent.SUPPORT],
                        )
                    )
                unchecked_secondary_hypotheses = [
                    value
                    for value in temporal_audit.unchecked_milestone_hypotheses
                    if value != temporal_audit.target_number
                ]
                if unchecked_secondary_hypotheses:
                    gaps.append(
                        ResearchGap(
                            dimension_id=dimension.id,
                            kind=GapKind.MILESTONE_HYPOTHESIS_NOT_CHECKED,
                            reason=(
                                "explicit milestone hypothesis/hypotheses have not received a "
                                "dedicated successful search plus replayable full-text check: "
                                f"{unchecked_secondary_hypotheses}; they are not presumed true"
                            ),
                            suggested_query_intents=[
                                QueryIntent.SUPPORT,
                                QueryIntent.CHANGE_HISTORY,
                            ],
                        )
                    )
            if temporal_audit.latest_update_required:
                if not temporal_audit.latest_update_checked:
                    gaps.append(
                        ResearchGap(
                            dimension_id=dimension.id,
                            kind=GapKind.LATEST_UPDATE_NOT_CHECKED,
                            reason=(
                                "a successful latest-update search has not yet produced replayable "
                                "full text; the current state cannot be established"
                            ),
                            suggested_query_intents=[QueryIntent.CHANGE_HISTORY],
                        )
                    )
                elif not temporal_audit.latest_update_fresh:
                    gaps.append(
                        ResearchGap(
                            dimension_id=dimension.id,
                            kind=GapKind.LATEST_UPDATE_STALE,
                            reason=(
                                "latest-update full text was acquired, but no verifiable evidence "
                                f"date falls within {temporal_audit.freshness_window_days} days of "
                                f"the as-of date; observed dates: {temporal_audit.latest_evidence_dates}"
                            ),
                            suggested_query_intents=[QueryIntent.CHANGE_HISTORY],
                        )
                    )
                elif (
                    temporal_audit.newer_event_required
                    and not temporal_audit.newer_milestones
                ):
                    gaps.append(
                        ResearchGap(
                            dimension_id=dimension.id,
                            kind=GapKind.LATEST_MILESTONE_NOT_FOUND,
                            reason=(
                                "the question explicitly requires a post-target/latest milestone, "
                                "but no larger same-unit milestone was found in replayable full text"
                            ),
                            suggested_query_intents=[QueryIntent.CHANGE_HISTORY],
                        )
                    )
        if (
            dimension.id == plan.dimensions[0].id
            and document_identity_audit
            and document_identity_audit.required_document_type
        ):
            if not document_identity_audit.required_document_acquired:
                gaps.append(
                    ResearchGap(
                        dimension_id=dimension.id,
                        kind=GapKind.REQUIRED_DOCUMENT_NOT_ACQUIRED,
                        reason=(
                            "no acquired replayable file matches the requested document type; "
                            "landing pages, search titles, and interim/results announcements do not qualify"
                        ),
                        suggested_query_intents=[QueryIntent.SUPPORT],
                    )
                )
            elif not document_identity_audit.latest_document_acquired:
                gaps.append(
                    ResearchGap(
                        dimension_id=dimension.id,
                        kind=GapKind.LATEST_DOCUMENT_NOT_ACQUIRED,
                        reason=(
                            "a matching document was acquired, but not the latest year offered by "
                            f"the navigated official source ({document_identity_audit.latest_offered_year})"
                        ),
                        suggested_query_intents=[QueryIntent.SUPPORT, QueryIntent.CHANGE_HISTORY],
                    )
                )
        coverage.append(
            DimensionCoverage(
                dimension_id=dimension.id,
                attempted_intents=attempted_intents,
                successful_query_intents=successful_intents,
                discovered_candidate_count=len(candidate_urls_by_dimension.get(dimension.id, set())),
                replayable_source_count=len(sources),
                replayable_block_count=sum(source.replayable_block_count for source in sources),
                distinct_domains=distinct_domains,
                keyword_hits=keyword_hits,
                gaps=gaps,
            )
        )
    return coverage


def decide_stop(
    *,
    round_number: int,
    spec: ResearchRunSpec,
    coverage: list[DimensionCoverage],
    query_attempts: list[QueryAttempt],
    newly_replayable_sources: int,
    remaining_candidate_count: int,
    total_replayable_source_count: int | None = None,
    acquisition_time_exhausted: bool = False,
    closure_audit: DynamicStopAudit | None = None,
) -> StopDecision:
    gaps = [gap for item in coverage for gap in item.gaps if gap.blocking]
    total_sources = (
        total_replayable_source_count
        if total_replayable_source_count is not None
        else sum(item.replayable_source_count for item in coverage)
    )
    closure_blockers = closure_audit.blocking_gate_ids if closure_audit else []
    if not gaps and not closure_blockers:
        return StopDecision(
            outcome=StopOutcome.ACQUISITION_SUFFICIENT,
            round_number=round_number,
            reasons=[
                "all deterministic evidence-acquisition gates passed",
                "all applicable dynamic closure gates passed",
            ] if closure_audit else ["all deterministic evidence-acquisition gates passed"],
            unresolved_gaps=[],
            newly_replayable_sources=newly_replayable_sources,
            total_replayable_sources=total_sources,
            closure_audit=closure_audit,
        )
    provider_success = any(item.status == "succeeded" for item in query_attempts)
    if not provider_success and total_sources == 0:
        return StopDecision(
            outcome=StopOutcome.BLOCKED,
            round_number=round_number,
            reasons=["no search provider completed successfully and no replayable source exists"],
            unresolved_gaps=gaps,
            newly_replayable_sources=newly_replayable_sources,
            total_replayable_sources=0,
            closure_audit=closure_audit,
        )
    can_continue = (
        round_number < spec.maximum_rounds
        and remaining_candidate_count > 0
        and total_sources < spec.maximum_fetches
        and not acquisition_time_exhausted
    )
    if can_continue:
        return StopDecision(
            outcome=StopOutcome.CONTINUE,
            round_number=round_number,
            reasons=[
                f"{len(gaps)} blocking evidence gaps remain",
                f"{len(closure_blockers)} dynamic closure gates remain",
                f"{remaining_candidate_count} unvisited candidates remain within the fetch budget",
            ],
            unresolved_gaps=gaps,
            newly_replayable_sources=newly_replayable_sources,
            total_replayable_sources=total_sources,
            closure_audit=closure_audit,
        )
    reasons = [
        f"{len(gaps)} blocking evidence gaps remain",
        f"{len(closure_blockers)} dynamic closure gates remain",
    ]
    if round_number >= spec.maximum_rounds:
        reasons.append("maximum round count reached")
    if remaining_candidate_count == 0:
        reasons.append("candidate pool exhausted")
    if acquisition_time_exhausted:
        reasons.append("maximum acquisition wall-clock budget reached")
    return StopDecision(
        outcome=StopOutcome.EXHAUSTED,
        round_number=round_number,
        reasons=reasons,
        unresolved_gaps=gaps,
        newly_replayable_sources=newly_replayable_sources,
        total_replayable_sources=total_sources,
        closure_audit=closure_audit,
    )
