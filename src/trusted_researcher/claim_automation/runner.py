"""Generate governed proposed Claims from replayable navigation blocks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from .contracts import ClaimGenerationBatchSpec, ClaimGenerationSpec, GeneratedClaimBatch
from .gates import GATE_ALGORITHM_VERSION, validate_candidate
from ..environment import load_env_file
from ..governance import (
    ModelAccessRequest,
    ModelDeployment,
    Sensitivity,
    decide_model_access,
)
from ..llm import DeepSeekProvider, ModelProviderError, estimate_token_cost
from ..task_store import TaskStore


SYSTEM_PROMPT = """You generate candidate research Claims from supplied immutable evidence blocks.
Return one JSON object only. Never use outside knowledge. Every Claim must remain status=\"proposed\".
Every evidence exact_quote must equal the complete supplied block text byte-for-byte; never shorten or
paraphrase the quote. Produce atomic, materially useful Claims, not marketing summaries. Distinguish
product capability, policy promise, retention behavior, audit availability, limitations, conflicts,
and quantitative pricing. Do not turn a vendor statement into an independently verified fact.

For each Claim return:
- external_id: sequential F4-A001, F4-A002, ...
- statement: concise Chinese statement
- source_language_statement: concise English factual statement whose material words and numbers occur
  in its cited evidence
- claim_type: quantitative|capability|policy|retention|audit|limitation|conflict
- subject, temporal_scope, numeric_value, unit, billing_basis, qualifiers, materiality,
  model_confidence, status, evidence

Quantitative Claims require time scope, numeric value, unit, and billing basis. If evidence shows an
exception or scope boundary, express it as a qualifier or separate limitation Claim. Cover every
requested topic when the blocks permit it.
"""


def normalize_model_payload(value: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Normalize a narrow set of provider formatting aliases, never evidence content."""

    normalized = deepcopy(value)
    repairs: list[str] = []
    confidence_aliases = {
        "high": 0.9,
        "medium": 0.6,
        "moderate": 0.6,
        "low": 0.3,
    }
    relation_aliases = {
        "direct": "supports",
        "support": "supports",
        "supporting": "supports",
        "limiting": "qualifies",
        "qualification": "qualifies",
        "contradictory": "refutes",
        "contradiction": "refutes",
        "contradict": "refutes",
        "contradicts": "refutes",
        "counterevidence": "refutes",
        "opposes": "refutes",
        "change_history": "context",
        "limitation": "qualifies",
    }
    for index, claim in enumerate(normalized.get("claims", [])):
        if not isinstance(claim, dict):
            continue
        if claim.get("status") in {"draft", "revised"}:
            prior_status = claim["status"]
            claim["status"] = "proposed"
            repairs.append(f"claims.{index}.status:{prior_status}_to_proposed")
        temporal_scope = claim.get("temporal_scope")
        if isinstance(temporal_scope, dict):
            start = temporal_scope.get("start") or temporal_scope.get("from")
            end = temporal_scope.get("end") or temporal_scope.get("to")
            if start and end:
                claim["temporal_scope"] = f"{start} to {end}"
            elif start or end:
                claim["temporal_scope"] = str(start or end)
            else:
                claim["temporal_scope"] = json.dumps(
                    temporal_scope, ensure_ascii=False, sort_keys=True
                )
            repairs.append(f"claims.{index}.temporal_scope:object_to_string")
        if "qualifiers" in claim and (
            claim.get("qualifiers") is None or claim.get("qualifiers") == {}
        ):
            source_kind = "null" if claim.get("qualifiers") is None else "empty_object"
            claim["qualifiers"] = []
            repairs.append(f"claims.{index}.qualifiers:{source_kind}_to_empty_list")
        elif isinstance(claim.get("qualifiers"), str):
            claim["qualifiers"] = [claim["qualifiers"]]
            repairs.append(f"claims.{index}.qualifiers:string_to_list")
        materiality = claim.get("materiality")
        if "materiality" in claim and materiality is None:
            claim.pop("materiality")
            repairs.append(f"claims.{index}.materiality:null_to_default_material")
        elif materiality in {
            "stated",
            "important",
            "key",
            "high",
            "medium",
            "policy",
            "requirement",
            "高",
            "中",
            "重要",
            "关键",
        }:
            claim["materiality"] = "material"
            repairs.append(f"claims.{index}.materiality:{materiality}_alias_to_material")
        elif materiality in {"low", "低"}:
            claim["materiality"] = "non_material"
            repairs.append(f"claims.{index}.materiality:low_alias_to_non_material")
        if isinstance(materiality, str) and materiality not in {
            "material",
            "non_material",
        }:
            lowered_materiality = materiality.casefold().strip()
            if any(
                marker in lowered_materiality
                for marker in (
                    "non-material",
                    "non material",
                    "immaterial",
                    "minor",
                    "incidental",
                    "非重大",
                    "不重要",
                    "次要",
                )
            ):
                claim["materiality"] = "non_material"
                repairs.append(
                    f"claims.{index}.materiality:descriptive_alias_to_non_material"
                )
            elif any(
                marker in lowered_materiality
                for marker in (
                    "key",
                    "material",
                    "important",
                    "major",
                    "significant",
                    "critical",
                    "重要",
                    "关键",
                    "重大",
                    "核心",
                )
            ):
                claim["materiality"] = "material"
                repairs.append(
                    f"claims.{index}.materiality:descriptive_alias_to_material"
                )
        confidence = claim.get("model_confidence")
        if isinstance(confidence, dict) and isinstance(confidence.get("level"), str):
            label = confidence["level"].lower()
            if label in confidence_aliases:
                claim["model_confidence"] = confidence_aliases[label]
                repairs.append(
                    f"claims.{index}.model_confidence.level:label_to_number"
                )
                confidence = claim["model_confidence"]
        if isinstance(confidence, str) and confidence.lower() in confidence_aliases:
            claim["model_confidence"] = confidence_aliases[confidence.lower()]
            repairs.append(f"claims.{index}.model_confidence:label_to_number")
        evidence_values = claim.get("evidence", [])
        if isinstance(evidence_values, (str, dict)):
            evidence_values = [evidence_values]
            claim["evidence"] = evidence_values
            repairs.append(f"claims.{index}.evidence:single_value_to_list")
        for evidence_index, raw_evidence in enumerate(evidence_values):
            if isinstance(raw_evidence, str):
                evidence = {"exact_quote": raw_evidence, "relation": "supports"}
                evidence_values[evidence_index] = evidence
                repairs.append(
                    f"claims.{index}.evidence.{evidence_index}:quote_string_to_reference"
                )
            elif isinstance(raw_evidence, dict):
                evidence = raw_evidence
            else:
                continue
            quote_alias = next(
                (
                    key
                    for key in ("text", "block_text", "excerpt")
                    if "exact_quote" not in evidence and isinstance(evidence.get(key), str)
                ),
                None,
            )
            if quote_alias:
                evidence["exact_quote"] = evidence.pop(quote_alias)
                repairs.append(
                    f"claims.{index}.evidence.{evidence_index}.{quote_alias}:alias_to_exact_quote"
                )
            if "source_url" in evidence:
                evidence.pop("source_url")
                repairs.append(
                    f"claims.{index}.evidence.{evidence_index}.source_url:prompt_metadata_removed"
                )
            if "external_id" in evidence and evidence.get("block_id"):
                evidence.pop("external_id")
                repairs.append(
                    f"claims.{index}.evidence.{evidence_index}.external_id:metadata_removed"
                )
            relationship = evidence.pop("relationship", None)
            if "relation" not in evidence and isinstance(relationship, str):
                evidence["relation"] = relationship
                repairs.append(
                    f"claims.{index}.evidence.{evidence_index}.relationship:alias_to_relation"
                )
            elif relationship is not None:
                repairs.append(
                    f"claims.{index}.evidence.{evidence_index}.relationship:duplicate_removed"
                )
            relation = evidence.get("relation")
            if isinstance(relation, str) and relation.lower() in relation_aliases:
                evidence["relation"] = relation_aliases[relation.lower()]
                repairs.append(
                    f"claims.{index}.evidence.{evidence_index}.relation:alias_normalized"
                )
    for field in ("generation_notes", "omitted_uncertain_topics"):
        if isinstance(normalized.get(field), str):
            normalized[field] = [normalized[field]]
            repairs.append(f"{field}:string_to_list")
        elif isinstance(normalized.get(field), dict):
            normalized[field] = [
                f"{key}: {json.dumps(item, ensure_ascii=False, sort_keys=True)}"
                if not isinstance(item, str)
                else f"{key}: {item}"
                for key, item in normalized[field].items()
            ]
            repairs.append(f"{field}:object_to_keyed_string_list")
    return normalized, repairs


def _select_batch_blocks(
    navigation: dict[str, Any], batch_spec: ClaimGenerationBatchSpec
) -> list[dict[str, Any]]:
    selected = navigation["selected_blocks"]
    relevant = [
        item for item in selected if set(item.get("topic_ids", [])) & set(batch_spec.topic_ids)
    ]
    primary = [
        item
        for item in relevant
        if item.get("source_role") in {"subject_primary", "upstream_primary"}
    ]
    other = [item for item in relevant if item not in primary]
    ordered = primary + other
    chosen: list[dict[str, Any]] = []
    covered: set[str] = set()
    for topic_id in batch_spec.topic_ids:
        candidate = next((item for item in ordered if topic_id in item.get("topic_ids", [])), None)
        if candidate and candidate["block_id"] not in {item["block_id"] for item in chosen}:
            chosen.append(candidate)
            covered.update(candidate.get("topic_ids", []))
    for item in ordered:
        if len(chosen) >= batch_spec.max_input_blocks:
            break
        if item["block_id"] in {row["block_id"] for row in chosen}:
            continue
        chosen.append(item)
        covered.update(item.get("topic_ids", []))
    missing = set(batch_spec.topic_ids) - covered
    if missing:
        raise ValueError(
            f"navigation input leaves batch {batch_spec.id} topics uncovered: {sorted(missing)}"
        )
    return chosen


def _prompt_payload(
    spec: ClaimGenerationSpec,
    batch_spec: ClaimGenerationBatchSpec,
    blocks: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "as_of": spec.as_of,
        "target_language": spec.target_language,
        "source_language": spec.source_language,
        "batch_id": batch_spec.id,
        "claim_count": {
            "minimum": batch_spec.minimum_claims,
            "maximum": batch_spec.maximum_claims,
        },
        "required_topic_ids": batch_spec.topic_ids,
        "blocks": [
            {
                "block_id": item["block_id"],
                "source_url": item["source_url"],
                "source_role": item.get("source_role"),
                "topic_ids": item.get("topic_ids", []),
                "heading_context": item.get("heading_context"),
                "text": item["text"],
            }
            for item in blocks
        ],
    }


def _build_user_prompt(
    spec: ClaimGenerationSpec,
    batch_spec: ClaimGenerationBatchSpec,
    payload: dict[str, Any],
    *,
    external_id_start: int,
) -> str:
    blocks_json = json.dumps(payload["blocks"], ensure_ascii=False, separators=(",", ":"))
    id_end = external_id_start + batch_spec.maximum_claims - 1
    limitation_instruction = ""
    if "retention" in batch_spec.topic_ids:
        limitation_instruction = (
            "Include a limitation Claim explaining why the supplied evidence does not support an "
            "unconditional assertion that all Cursor data is never retained.\n"
        )
    return f"""Generate {batch_spec.minimum_claims} to {batch_spec.maximum_claims} candidate Claims from the evidence blocks below.
This is bounded batch {batch_spec.id}. Cover these topics when supported: {', '.join(batch_spec.topic_ids)}.
Use sequential external IDs beginning with F4-A{external_id_start:03d}; do not use an ID above F4-A{id_end:03d}.
{limitation_instruction}The top-level JSON object must contain exactly: schema_version, claims, generation_notes,
omitted_uncertain_topics. Do not echo this request and do not return the evidence_blocks list as a
top-level field.

Each item in claims must contain exactly: external_id, statement, source_language_statement,
claim_type, subject, temporal_scope, numeric_value, unit, billing_basis, qualifiers, materiality,
model_confidence, status, evidence. Use JSON strings for numeric_value, including a combined string
when one Claim contains multiple price points. Each evidence item must contain exactly block_id,
exact_quote, relation. Copy the complete block text into exact_quote. qualifiers must be a JSON array;
materiality must be material or non_material; model_confidence must be a number from 0 to 1; relation
must be supports, refutes, qualifies, or context.

Evidence blocks (metadata is context; only text is quotable evidence):
{blocks_json}
"""


def run_claim_generation(
    spec_path: Path,
    navigation_path: Path,
    *,
    output_path: Path | None = None,
    blind_review_path: Path | None = None,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    spec = ClaimGenerationSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
    navigation = json.loads(navigation_path.read_text(encoding="utf-8"))
    if navigation["task_id"] != str(spec.task_id):
        raise ValueError("navigation report belongs to a different task")
    prompt_template_hash = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()

    with TaskStore() as store:
        context = store.get_task_context(spec.task_id)
        sensitivity = Sensitivity(context["sensitivity"])
        decision = decide_model_access(
            ModelAccessRequest(
                sensitivity=sensitivity,
                deployment=ModelDeployment.REMOTE_SHARED,
                sends_raw_content=True,
                task_owner_authorized=spec.owner_authorized,
                data_minimized=True,
            )
        )
        if not decision.allowed:
            raise PermissionError(f"model access denied: {decision.reason_code}")
        provider = DeepSeekProvider(
            api_key=os.environ["DEEPSEEK_API_KEY"],
            base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=spec.model,
        )
        generated: list[tuple[Any, UUID, str]] = []
        batch_runs: list[dict[str, Any]] = []
        schema_normalizations: list[str] = []
        next_external_id = 1
        for batch_spec in spec.batches:
            blocks = _select_batch_blocks(navigation, batch_spec)
            prompt_payload = _prompt_payload(spec, batch_spec, blocks)
            user_prompt = _build_user_prompt(
                spec,
                batch_spec,
                prompt_payload,
                external_id_start=next_external_id,
            )
            input_artifact_id, _, input_digest = store.save_json(
                task_id=spec.task_id,
                artifact_kind="claim_generation_input",
                filename=f"claim-generation-input-{batch_spec.id}.json",
                value={
                    "schema_version": "0.2.0",
                    "generation_id": spec.id,
                    "batch_id": batch_spec.id,
                    "task_id": str(spec.task_id),
                    "navigation_id": navigation["navigation_id"],
                    "selected_block_count": len(blocks),
                    "prompt_template_sha256": prompt_template_hash,
                    "blocks": prompt_payload["blocks"],
                },
                sensitivity=context["sensitivity"],
            )
            batch_result = None
            for attempt in range(1, 3):
                model_run_id = store.start_model_run(
                    task_id=spec.task_id,
                    provider=spec.provider,
                    model=spec.model,
                    purpose="F4_candidate_claim_generation_batch",
                    prompt_template_sha256=prompt_template_hash,
                    input_artifact_ids=[input_artifact_id],
                    raw_sensitive_data_sent=sensitivity != Sensitivity.PUBLIC,
                    policy_decision=decision.model_dump(mode="json"),
                    request_metadata={
                        "generation_id": spec.id,
                        "batch_id": batch_spec.id,
                        "attempt": attempt,
                        "topic_ids": batch_spec.topic_ids,
                        "selected_block_count": len(blocks),
                        "input_sha256": input_digest,
                        "response_format": "json_object",
                        "thinking_enabled": getattr(provider, "thinking_enabled", False),
                        "reasoning_effort": getattr(provider, "reasoning_effort", None),
                        "pricing_snapshot": spec.pricing.model_dump(mode="json"),
                    },
                )
                output_artifact_id = None
                output_digest = None
                try:
                    response = provider.generate_json(
                        system_prompt=SYSTEM_PROMPT,
                        user_prompt=user_prompt,
                        max_tokens=batch_spec.max_output_tokens,
                    )
                    output_artifact_id, _, output_digest = store.save_json(
                        task_id=spec.task_id,
                        artifact_kind="claim_generation_model_output",
                        filename=(
                            f"claim-generation-model-output-{batch_spec.id}-attempt-{attempt}.json"
                        ),
                        value=response.content,
                        sensitivity=context["sensitivity"],
                    )
                    normalized_payload, normalizations = normalize_model_payload(response.content)
                    parsed_batch = GeneratedClaimBatch.model_validate(normalized_payload)
                    if not (
                        batch_spec.minimum_claims
                        <= len(parsed_batch.claims)
                        <= batch_spec.maximum_claims
                    ):
                        raise ValueError(
                            f"batch {batch_spec.id} returned {len(parsed_batch.claims)} claims; "
                            f"expected {batch_spec.minimum_claims}-{batch_spec.maximum_claims}"
                        )
                except (ModelProviderError, ValidationError, ValueError) as error:
                    error_code = (
                        error.code if isinstance(error, ModelProviderError) else type(error).__name__
                    )
                    diagnostics = error.diagnostics if isinstance(error, ModelProviderError) else {}
                    estimated_cost, cost_basis = estimate_token_cost(
                        spec.pricing,
                        input_tokens=diagnostics.get("input_tokens"),
                        prompt_cache_hit_tokens=diagnostics.get("prompt_cache_hit_tokens"),
                        prompt_cache_miss_tokens=diagnostics.get("prompt_cache_miss_tokens"),
                        output_tokens=diagnostics.get("output_tokens"),
                    )
                    invalid_output_artifact_id = output_artifact_id
                    if isinstance(error, ModelProviderError) and error.raw_content is not None:
                        invalid_output_artifact_id, _, _ = store.save_json(
                            task_id=spec.task_id,
                            artifact_kind="claim_generation_invalid_model_output",
                            filename=(
                                f"claim-generation-invalid-{batch_spec.id}-attempt-{attempt}.json"
                            ),
                            value={
                                "schema_version": "0.2.0",
                                "generation_id": spec.id,
                                "batch_id": batch_spec.id,
                                "attempt": attempt,
                                "error_code": error.code,
                                "diagnostics": diagnostics,
                                "raw_content": error.raw_content,
                            },
                            sensitivity=context["sensitivity"],
                        )
                    store.finish_model_run(
                        task_id=spec.task_id,
                        model_run_id=model_run_id,
                        output_artifact_id=invalid_output_artifact_id,
                        latency_ms=diagnostics.get("latency_ms"),
                        input_tokens=diagnostics.get("input_tokens"),
                        prompt_cache_hit_tokens=diagnostics.get("prompt_cache_hit_tokens"),
                        prompt_cache_miss_tokens=diagnostics.get("prompt_cache_miss_tokens"),
                        output_tokens=diagnostics.get("output_tokens"),
                        total_tokens=diagnostics.get("total_tokens"),
                        estimated_cost=estimated_cost,
                        cost_currency=spec.pricing.currency,
                        cost_basis=cost_basis,
                        error_code=error_code,
                    )
                    store.append_event(
                        spec.task_id,
                        "claim_automation.model_failed",
                        "governed-claim-generator",
                        {
                            "generation_id": spec.id,
                            "batch_id": batch_spec.id,
                            "attempt": attempt,
                            "model_run_id": str(model_run_id),
                            "error_code": error_code,
                            "invalid_output_artifact_id": (
                                str(invalid_output_artifact_id)
                                if invalid_output_artifact_id
                                else None
                            ),
                            "finish_reason": diagnostics.get("finish_reason"),
                        },
                    )
                    if attempt < 2:
                        continue
                    raise
                assert output_artifact_id is not None and output_digest is not None
                estimated_cost, cost_basis = estimate_token_cost(
                    spec.pricing,
                    input_tokens=response.input_tokens,
                    prompt_cache_hit_tokens=response.prompt_cache_hit_tokens,
                    prompt_cache_miss_tokens=response.prompt_cache_miss_tokens,
                    output_tokens=response.output_tokens,
                )
                store.finish_model_run(
                    task_id=spec.task_id,
                    model_run_id=model_run_id,
                    output_artifact_id=output_artifact_id,
                    latency_ms=response.latency_ms,
                    input_tokens=response.input_tokens,
                    prompt_cache_hit_tokens=response.prompt_cache_hit_tokens,
                    prompt_cache_miss_tokens=response.prompt_cache_miss_tokens,
                    output_tokens=response.output_tokens,
                    total_tokens=response.total_tokens,
                    estimated_cost=estimated_cost,
                    cost_currency=spec.pricing.currency,
                    cost_basis=cost_basis,
                    error_code=None,
                )
                for claim in parsed_batch.claims:
                    generated.append(
                        (
                            claim.model_copy(
                                update={"external_id": f"F4-A{next_external_id:03d}"}
                            ),
                            model_run_id,
                            batch_spec.id,
                        )
                    )
                    next_external_id += 1
                schema_normalizations.extend(
                    f"{batch_spec.id}:{item}" for item in normalizations
                )
                batch_result = {
                    "batch_id": batch_spec.id,
                    "topic_ids": batch_spec.topic_ids,
                    "attempt": attempt,
                    "model_run_id": str(model_run_id),
                    "request_id": response.request_id,
                    "latency_ms": response.latency_ms,
                    "selected_block_count": len(blocks),
                    "selected_block_ids": [item["block_id"] for item in blocks],
                    "input_artifact_id": str(input_artifact_id),
                    "model_output_artifact_id": str(output_artifact_id),
                    "model_output_sha256": output_digest,
                    "candidate_count": len(parsed_batch.claims),
                    "usage": {
                        "input_tokens": response.input_tokens,
                        "prompt_cache_hit_tokens": response.prompt_cache_hit_tokens,
                        "prompt_cache_miss_tokens": response.prompt_cache_miss_tokens,
                        "output_tokens": response.output_tokens,
                        "total_tokens": response.total_tokens,
                    },
                    "estimated_cost": estimated_cost,
                    "cost_currency": spec.pricing.currency,
                    "cost_basis": cost_basis,
                    "generation_notes": parsed_batch.generation_notes,
                    "omitted_uncertain_topics": parsed_batch.omitted_uncertain_topics,
                }
                break
            assert batch_result is not None
            batch_runs.append(batch_result)

        if not (spec.minimum_claims <= len(generated) <= spec.maximum_claims):
            raise ValueError(
                f"merged generation returned {len(generated)} claims; "
                f"expected {spec.minimum_claims}-{spec.maximum_claims}"
            )

        block_documents = store.load_json_artifacts(spec.task_id, "parsed_blocks")
        block_by_id = {
            str(block["id"]): block for document in block_documents for block in document
        }
        candidate_results = []
        for candidate, model_run_id, batch_id in generated:
            validation = validate_candidate(
                candidate,
                block_by_id,
                lambda artifact_id: store.load_artifact_bytes(spec.task_id, artifact_id),
            )
            (
                candidate_id,
                revision_id,
                revision_no,
                validation_run_id,
                became_current,
            ) = store.persist_claim_candidate_version(
                task_id=spec.task_id,
                model_run_id=model_run_id,
                candidate=candidate,
                gate_status=validation["gate_status"],
                validation=validation,
                gate_algorithm_version=GATE_ALGORITHM_VERSION,
                source_kind="model_output",
                actor_id="governed-claim-generator",
                change_reason=f"Model-proposed candidate from generation batch {batch_id}",
            )
            evidence_rows = []
            if validation["checks"]["all_block_ids_exist"] and validation["checks"]["all_quotes_exact"]:
                for reference in candidate.evidence:
                    block = block_by_id[str(reference.block_id)]
                    evidence_id = store.add_evidence_span(
                        task_id=spec.task_id,
                        artifact_id=UUID(str(block["artifact_id"])),
                        exact_quote=block["text"],
                        locator=block["locator"],
                    )
                    store.link_candidate_evidence(
                        task_id=spec.task_id,
                        candidate_id=candidate_id,
                        evidence_span_id=evidence_id,
                        relation=reference.relation,
                    )
                    evidence_rows.append(
                        {
                            "evidence_span_id": str(evidence_id),
                            "block_id": str(reference.block_id),
                            "source_url": block["source_url"],
                            "exact_quote": block["text"],
                            "locator": block["locator"],
                            "relation": reference.relation,
                        }
                    )
            candidate_results.append(
                {
                    "candidate_id": str(candidate_id),
                    "generation_batch_id": batch_id,
                    "model_run_id": str(model_run_id),
                    "revision": {
                        "revision_id": str(revision_id),
                        "revision_no": revision_no,
                        "validation_run_id": str(validation_run_id),
                        "became_current_projection": became_current,
                    },
                    **candidate.model_dump(mode="json", exclude={"evidence"}),
                    "validation": validation,
                    "evidence": evidence_rows,
                }
            )

        passed = [item for item in candidate_results if item["validation"]["gate_status"] == "passed"]
        blind_packet = {
            "schema_version": "0.1.0",
            "task_id": str(spec.task_id),
            "generation_id": spec.id,
            "instructions": (
                "Do not infer system confidence. For each candidate mark human_label as supported, "
                "overstated, missing_qualifier, or insufficient_evidence, and add notes."
            ),
            "items": [
                {
                    "candidate_external_id": item["external_id"],
                    "statement": item["statement"],
                    "source_language_statement": item["source_language_statement"],
                    "claim_type": item["claim_type"],
                    "subject": item["subject"],
                    "temporal_scope": item["temporal_scope"],
                    "numeric_value": item["numeric_value"],
                    "unit": item["unit"],
                    "billing_basis": item["billing_basis"],
                    "qualifiers": item["qualifiers"],
                    "evidence": [
                        {
                            "source_url": evidence["source_url"],
                            "exact_quote": evidence["exact_quote"],
                            "relation": evidence["relation"],
                        }
                        for evidence in item["evidence"]
                    ],
                    "human_label": None,
                    "human_notes": None,
                }
                for item in passed
            ],
        }
        store.save_json(
            task_id=spec.task_id,
            artifact_kind="claim_candidate_blind_review_packet",
            filename="claim-candidate-blind-review.json",
            value=blind_packet,
            sensitivity=context["sensitivity"],
        )
        result = {
            "schema_version": "0.2.0",
            "generation_id": spec.id,
            "task_id": str(spec.task_id),
            "navigation_id": navigation["navigation_id"],
            "provider": spec.provider,
            "model": spec.model,
            "model_run_ids": [item["model_run_id"] for item in batch_runs],
            "request_ids": [item["request_id"] for item in batch_runs],
            "latency_ms": sum(item["latency_ms"] for item in batch_runs),
            "usage": {
                name: sum((item["usage"][name] or 0) for item in batch_runs)
                for name in (
                    "input_tokens",
                    "prompt_cache_hit_tokens",
                    "prompt_cache_miss_tokens",
                    "output_tokens",
                    "total_tokens",
                )
            },
            "estimated_cost": round(
                sum((item["estimated_cost"] or 0) for item in batch_runs), 9
            ),
            "cost_currency": spec.pricing.currency,
            "pricing_snapshot": spec.pricing.model_dump(mode="json"),
            "prompt_template_sha256": prompt_template_hash,
            "batch_runs": batch_runs,
            "policy_decision": decision.model_dump(mode="json"),
            "candidate_count": len(candidate_results),
            "gate_passed_count": len(passed),
            "repair_count": sum(item["validation"]["gate_status"] == "repair" for item in candidate_results),
            "rejected_count": sum(item["validation"]["gate_status"] == "rejected" for item in candidate_results),
            "all_candidates_remain_proposed": all(item["status"] == "proposed" for item in candidate_results),
            "generation_notes": [
                note for item in batch_runs for note in item["generation_notes"]
            ],
            "omitted_uncertain_topics": sorted(
                {
                    topic
                    for item in batch_runs
                    for topic in item["omitted_uncertain_topics"]
                }
            ),
            "schema_normalizations": schema_normalizations,
            "candidates": candidate_results,
            "blind_review_item_count": len(blind_packet["items"]),
            "passed": bool(passed) and all(item["status"] == "proposed" for item in candidate_results),
        }
        result_artifact_id, _, result_digest = store.save_json(
            task_id=spec.task_id,
            artifact_kind="claim_automation_result",
            filename="claim-automation-result.json",
            value=result,
            sensitivity=context["sensitivity"],
        )
        result["artifact_id"] = str(result_artifact_id)
        result["sha256"] = result_digest
        store.append_event(
            spec.task_id,
            "claim_automation.generated",
            "governed-claim-generator",
            {
                "generation_id": spec.id,
                "model_run_ids": [item["model_run_id"] for item in batch_runs],
                "batch_count": len(batch_runs),
                "candidates": result["candidate_count"],
                "gate_passed": result["gate_passed_count"],
                "repair": result["repair_count"],
                "rejected": result["rejected_count"],
                "all_proposed": result["all_candidates_remain_proposed"],
                "artifact_id": str(result_artifact_id),
            },
        )
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if blind_review_path:
        blind_review_path.parent.mkdir(parents=True, exist_ok=True)
        blind_review_path.write_text(
            json.dumps(blind_packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate and gate proposed Claims")
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--navigation", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--blind-review", type=Path)
    args = parser.parse_args()
    result = run_claim_generation(
        args.spec,
        args.navigation,
        output_path=args.output,
        blind_review_path=args.blind_review,
    )
    print(
        json.dumps(
            {
                "task_id": result["task_id"],
                "model": result["model"],
                "candidates": result["candidate_count"],
                "gate_passed": result["gate_passed_count"],
                "repair": result["repair_count"],
                "rejected": result["rejected_count"],
                "all_proposed": result["all_candidates_remain_proposed"],
                "passed": result["passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
