from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest

from trusted_researcher.llm.base import ModelProviderError, StructuredModelResponse
from trusted_researcher.research_controller.controller import _parser
from trusted_researcher.research_controller.intake import (
    IntakeDraft,
    confirm_scope_card,
    intake_question,
    materialize_scope,
    normalize_intake_payload,
)


RAW_QUESTION = "关于海力士的股价大幅波动以及后续长鑫科技上市后对其的冲击调查"


def _draft_value() -> dict[str, Any]:
    return {
        "title": "SK hynix 股价波动与 CXMT 潜在上市冲击调查",
        "normalized_question": (
            "核验海力士所指主体和证券代码，确认过去十二个月股价波动区间及驱动因素；"
            "另行核验长鑫科技对应主体、上市状态、融资与产能计划，再评估其对产品价格、"
            "份额、估值和股价风险的条件性影响。"
        ),
        "entities": [
            {
                "mention": "海力士",
                "selected_name": "SK hynix Inc.",
                "entity_type": "上市公司",
                "identifiers": {"ticker": "000660", "exchange": "KRX"},
                "aliases": ["SK海力士", "SK hynix"],
                "candidate_official_domains": ["skhynix.com"],
                "confidence": 0.97,
                "resolution_status": "assumed_pending_verification",
                "alternatives": [],
                "rationale": "中文财经语境下通常指韩国存储芯片公司，但仍需官方资料核验。",
            },
            {
                "mention": "长鑫科技",
                "selected_name": "长鑫存储技术有限公司（CXMT）或其拟上市主体",
                "entity_type": "未上市半导体企业/拟上市主体",
                "identifiers": {},
                "aliases": ["长鑫存储", "CXMT"],
                "candidate_official_domains": ["cxmt.com"],
                "confidence": 0.84,
                "resolution_status": "assumed_pending_verification",
                "alternatives": ["其他名称相近的长鑫科技主体"],
                "rationale": "结合存储芯片竞争语境选择 CXMT，但上市法律主体必须从监管文件确认。",
            },
        ],
        "time_scope": {
            "as_of": "2026-07-22",
            "lookback_start": "2025-07-22",
            "lookback_description": "以过去十二个月为主，必要时回溯存储周期起点",
            "forecast_horizon_months": 36,
            "rationale": "需要同时解释已发生波动和上市后可能影响。",
        },
        "focus_areas": [
            {
                "label": label,
                "objective": objective,
                "importance": "critical" if index < 3 else "high",
                "source_needs": ["官方/监管一手资料", "独立交叉来源"],
            }
            for index, (label, objective) in enumerate(
                [
                    ("主体与事件状态", "确认两个主体、证券标识和长鑫上市实际进度。"),
                    ("价格波动事实", "取得可复查历史价格并识别主要波动窗口。"),
                    ("波动驱动", "检验业绩、供需、产品和宏观事件与价格窗口关系。"),
                    ("竞争重叠", "比较产品、技术、产能、客户和地域市场重叠。"),
                    ("冲击机制", "分析价格、份额、资本开支和估值传导路径。"),
                    ("情景与反证", "给出多情景、缓冲因素、反证和可观察指标。"),
                ]
            )
        ],
        "assumptions": [],
        "ambiguities": [
            {
                "question": "长鑫科技是否确指 CXMT 及其哪一个拟上市法律主体？",
                "options": ["CXMT 或其重组后拟上市主体", "其他名称相近主体"],
                "selected_default": "CXMT 或其重组后拟上市主体",
                "materiality": "critical",
                "blocking": False,
                "rationale": "可以采用高概率默认解释继续，但必须优先核验监管文件。",
            }
        ],
        "conditioned_events": [
            {
                "mention": "长鑫科技上市后",
                "classification": "conditional",
                "evidence_status": "unverified",
                "research_requirement": "先核验是否申报、受理、发行或上市，再评估融资转化为有效产能的时滞。",
            }
        ],
    }


def test_normalize_intake_keeps_a_differently_worded_default_selectable() -> None:
    value = _draft_value()
    value["ambiguities"][0]["selected_default"] = "CXMT"

    normalized, repairs = normalize_intake_payload(value)

    assert normalized["ambiguities"][0]["options"][-1] == "CXMT"
    assert "ambiguities.0.selected_default:added_to_options" in repairs


def test_materialize_scope_keeps_defaults_visible_and_does_not_seed_domains_as_fact() -> None:
    draft = IntakeDraft.model_validate(_draft_value())
    card, spec = materialize_scope(
        draft,
        original_question=RAW_QUESTION,
        as_of=date(2026, 7, 22),
        language="zh-CN",
        provider="fake",
        model="fake-model",
    )
    assert card.safe_to_proceed is True
    assert card.status == "ready_with_disclosed_assumptions"
    assert RAW_QUESTION in card.normalized_question
    assert card.conditioned_events[0].evidence_status == "unverified"
    assert any("海力士" in item.statement and "需一手资料核验" in item.statement for item in card.assumptions)
    assert any("长鑫科技上市后" in item.statement and "不能预设为已发生" in item.statement for item in card.assumptions)
    assert spec.subject_domains == []
    assert spec.minimum_dimensions == 6
    assert spec.maximum_dimensions == 7


def test_unresolved_material_entity_requires_confirmation() -> None:
    value = _draft_value()
    value["entities"][1]["confidence"] = 0.4
    value["entities"][1]["resolution_status"] = "unresolved"
    value["ambiguities"][0]["blocking"] = True
    value["ambiguities"][0]["selected_default"] = None
    card, _ = materialize_scope(
        IntakeDraft.model_validate(value),
        original_question=RAW_QUESTION,
        as_of=date(2026, 7, 22),
        language="zh-CN",
        provider="fake",
        model="fake-model",
    )
    assert card.safe_to_proceed is False
    assert card.status == "needs_confirmation"
    assert card.confirmation_reasons


def test_live_provider_shape_is_normalized_and_research_resolvable_gaps_do_not_block() -> None:
    value = _draft_value()
    value["normalized_question"] = "调查海力士自[指定时期]以来的股价波动，并核验长鑫上市状态。"
    value["entities"][0]["identifiers"] = ["KRX: 000660", "ISIN: KR7000660001"]
    value["entities"][0]["confidence"] = "high"
    value["entities"][1]["identifiers"] = []
    value["entities"][1]["confidence"] = "high"
    value["focus_areas"][0]["importance"] = "核心现象，是研究的基础。"
    value["focus_areas"][0]["source_needs"] = "历史股价数据、财务报告、行业新闻"
    value["assumptions"] = [
        {
            "statement": "股价波动需要核验。",
            "basis": "来自用户问题。",
            "materiality": "高，是整个研究的起点。",
            "must_verify": True,
            "requires_confirmation": False,
        }
    ]
    value["ambiguities"][0]["blocking"] = True
    value["ambiguities"][0]["selected_default"] = "从过去十二个月价格数据识别窗口"
    normalized, repairs = normalize_intake_payload(value)
    draft = IntakeDraft.model_validate(normalized)
    card, _ = materialize_scope(
        draft,
        original_question=RAW_QUESTION,
        as_of=date(2026, 7, 22),
        language="zh-CN",
        provider="fake",
        model="fake-model",
        response_repairs=tuple(repairs),
    )
    assert draft.entities[0].identifiers == {"KRX": "000660", "ISIN": "KR7000660001"}
    assert draft.entities[0].confidence == 0.85
    assert draft.focus_areas[0].importance == "critical"
    assert draft.focus_areas[0].source_needs == ["历史股价数据", "财务报告", "行业新闻"]
    assert card.safe_to_proceed is True
    assert card.ambiguities[0].blocking is False
    assert "ambiguities.0.blocking:false:disclosed_default_selected" in card.scope_decisions
    assert "[指定时期]" not in card.normalized_question
    assert "待通过公开资料确定：指定时期" in card.normalized_question
    assert "normalized_question.placeholder:research_resolvable:指定时期" in card.scope_decisions
    assert repairs


def test_provider_status_and_boolean_shape_drift_is_normalized() -> None:
    value = _draft_value()
    value["entities"][1]["identifiers"] = {"stock_ticker": None, "rank": 2}
    value["assumptions"] = [
        {
            "statement": "The event premise must be verified.",
            "basis": "It is implied by the question.",
            "materiality": "critical",
            "must_verify": True,
            "requires_confirmation": "Confirm the event status.",
        }
    ]
    value["conditioned_events"][0]["classification"] = "Corporate Finance"

    normalized, repairs = normalize_intake_payload(value)
    draft = IntakeDraft.model_validate(normalized)

    assert draft.assumptions[0].requires_confirmation is True
    assert draft.conditioned_events[0].classification == "unknown_status"
    assert draft.entities[1].identifiers == {"rank": "2"}
    assert "entities.1.identifiers:drop_null_or_stringify" in repairs
    assert "assumptions.0.requires_confirmation:string_to_bool" in repairs
    assert "conditioned_events.0.classification:label_to_status" in repairs


class _Provider:
    name = "fake"
    model = "fake-model"

    def generate_json(self, **_: Any) -> StructuredModelResponse:
        return StructuredModelResponse(
            content=_draft_value(),
            model=self.model,
            request_id="req-intake",
            latency_ms=1.0,
            input_tokens=10,
            prompt_cache_hit_tokens=0,
            prompt_cache_miss_tokens=10,
            output_tokens=100,
            total_tokens=110,
            finish_reason="stop",
        )


class _Store:
    def __init__(self) -> None:
        self.saved: list[dict[str, Any]] = []
        self.finished: list[dict[str, Any]] = []
        self.events: list[tuple[Any, ...]] = []

    def save_json(self, **kwargs: Any) -> tuple[UUID, str, str]:
        self.saved.append(kwargs)
        return uuid4(), "object-key", "0" * 64

    def start_model_run(self, **_: Any) -> UUID:
        return uuid4()

    def finish_model_run(self, **kwargs: Any) -> None:
        self.finished.append(kwargs)

    def append_event(self, *args: Any) -> None:
        self.events.append(args)


def test_intake_persists_scope_card_and_generated_spec_in_one_task() -> None:
    store = _Store()
    card, spec, card_id, spec_id = intake_question(
        RAW_QUESTION,
        as_of=date(2026, 7, 22),
        language="zh-CN",
        sensitivity="public",
        created_by="test",
        owner_authorized=False,
        task_id=uuid4(),
        store=store,
        provider=_Provider(),
    )
    assert card_id and spec_id
    assert card.safe_to_proceed
    assert spec.question == card.normalized_question
    assert [item["artifact_kind"] for item in store.saved] == [
        "research_intake_input",
        "research_intake_model_output",
        "research_scope_card",
        "research_run_spec",
    ]
    assert store.finished[0]["error_code"] is None


def test_controller_cli_accepts_raw_question_or_spec_but_not_both() -> None:
    args = _parser().parse_args(["--question", RAW_QUESTION, "--as-of", "2026-07-22"])
    assert args.question == RAW_QUESTION
    assert args.spec is None
    scope_args = _parser().parse_args(["--scope-card", "scope.json"])
    assert scope_args.scope_card.name == "scope.json"


def test_intake_uses_disclosed_deterministic_fallback_after_model_failures() -> None:
    class BrokenProvider(_Provider):
        def generate_json(self, **_: Any) -> StructuredModelResponse:
            raise ModelProviderError(
                "invalid_structured_response",
                "invalid JSON",
                raw_content='{"title":',
            )

    store = _Store()
    card, spec, card_id, spec_id = intake_question(
        RAW_QUESTION,
        as_of=date(2026, 7, 22),
        language="zh-CN",
        sensitivity="public",
        created_by="test",
        owner_authorized=False,
        task_id=uuid4(),
        store=store,
        provider=BrokenProvider(),
    )
    assert card_id and spec_id
    assert card.provider == "deterministic_fallback"
    assert card.model == "intake-template-v1"
    assert card.safe_to_proceed is True
    assert spec.question == card.normalized_question
    assert "model_intake_failed:deterministic_fallback" in card.response_repairs
    assert [item["artifact_kind"] for item in store.saved][-3:] == [
        "research_intake_fallback",
        "research_scope_card",
        "research_run_spec",
    ]


def test_confirmed_scope_card_is_revalidated_before_research() -> None:
    value = _draft_value()
    value["entities"][1]["resolution_status"] = "unresolved"
    value["entities"][1]["confidence"] = 0.4
    value["ambiguities"][0]["blocking"] = True
    value["ambiguities"][0]["selected_default"] = None
    card, _ = materialize_scope(
        IntakeDraft.model_validate(value),
        original_question=RAW_QUESTION,
        as_of=date(2026, 7, 22),
        language="zh-CN",
        provider="fake",
        model="fake-model",
    )
    with pytest.raises(ValueError, match="blocking ambiguities"):
        confirm_scope_card(card)

    entities = list(card.entities)
    entities[1] = entities[1].model_copy(update={"resolution_status": "user_explicit"})
    ambiguities = list(card.ambiguities)
    ambiguities[0] = ambiguities[0].model_copy(update={"selected_default": "CXMT"})
    edited = card.model_copy(update={"entities": entities, "ambiguities": ambiguities})
    confirmed, spec = confirm_scope_card(edited)
    assert confirmed.safe_to_proceed is True
    assert "scope_card:user_confirmed" in confirmed.scope_decisions
    assert spec.question == confirmed.normalized_question
    assert any("CXMT" in value for value in spec.subject_entities)
