"""Build a stable, presentation-safe projection from task-scoped records."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from trusted_researcher.task_store import TaskStore


_STAGE_DEFINITIONS = (
    ("scope", "范围确认"),
    ("discover", "资料发现"),
    ("evidence", "证据构建"),
    ("counter", "反证"),
    ("verify", "验证"),
    ("report", "报告"),
)

_STATUS_LABELS = {
    "created": "等待开始",
    "running": "正在交叉验证",
    "review": "等待研究员复核",
    "completed": "研究已完成",
    "failed": "研究运行失败",
    "archived": "研究已归档",
}


def _latest(store: TaskStore, task_id: UUID, artifact_kind: str) -> Any | None:
    values = store.load_json_artifacts(task_id, artifact_kind)
    return values[-1] if values else None


def _event_rows(
    store: TaskStore, task_id: UUID, *, limit: int = 40
) -> list[dict[str, Any]]:
    with store.database.cursor() as cursor:
        rows = cursor.execute(
            """
            SELECT id, event_type, payload, created_at
            FROM task_event WHERE task_id = %s
            ORDER BY id DESC LIMIT %s
            """,
            (task_id, limit),
        ).fetchall()
    return [
        {"id": row[0], "event_type": row[1], "payload": row[2], "created_at": row[3]}
        for row in rows
    ]


def events_after(
    store: TaskStore, task_id: UUID, after_id: int, *, limit: int = 100
) -> list[dict[str, Any]]:
    """Return append-only audit events after a client cursor."""
    with store.database.cursor() as cursor:
        rows = cursor.execute(
            """
            SELECT id, event_type, payload, created_at
            FROM task_event
            WHERE task_id = %s AND id > %s
            ORDER BY id LIMIT %s
            """,
            (task_id, after_id, limit),
        ).fetchall()
    return [
        {"id": row[0], "event_type": row[1], "payload": row[2], "created_at": row[3]}
        for row in rows
    ]


def latest_event_id(store: TaskStore, task_id: UUID) -> int:
    with store.database.cursor() as cursor:
        row = cursor.execute(
            "SELECT coalesce(max(id), 0) FROM task_event WHERE task_id = %s", (task_id,)
        ).fetchone()
    return int(row[0])


def build_event_timeline(
    store: TaskStore, task_id: UUID, *, limit: int = 100
) -> dict[str, Any]:
    """Expose the redacted append-only audit log as a user-readable timeline."""
    with store.database.cursor() as cursor:
        total = cursor.execute(
            "SELECT count(*) FROM task_event WHERE task_id = %s", (task_id,)
        ).fetchone()[0]
        rows = cursor.execute(
            """
            SELECT id, event_type, actor_id, payload, created_at
            FROM task_event WHERE task_id = %s
            ORDER BY id DESC LIMIT %s
            """,
            (task_id, limit),
        ).fetchall()
    events = []
    for row in rows:
        event = {
            "id": row[0],
            "event_type": row[1],
            "payload": row[3],
            "created_at": row[4],
        }
        activity = activity_from_event(event)
        events.append(
            {
                **activity,
                "event_id": row[0],
                "event_type": row[1],
                "actor": row[2],
                "created_at": row[4].isoformat(),
                "details": row[3],
            }
        )
    return {"task_id": str(task_id), "total": int(total), "events": events}


def _domain(url: str | None) -> str:
    return urlparse(url or "").hostname or ""


def _source_category(source: dict[str, Any]) -> str:
    domain = str(
        source.get("registrable_domain") or _domain(source.get("final_url"))
    ).lower()
    content_type = str(source.get("content_type") or "").lower()
    method = " ".join(source.get("discovery_methods") or []).lower()
    if any(
        token in domain for token in ("sec.gov", "sse.com.cn", "fss.or.kr", "krx.co.kr")
    ):
        return "filings"
    if "market" in method or any(
        token in domain for token in ("finance", "investing", "futunn")
    ):
        return "market"
    if any(
        token in domain
        for token in ("reddit", "github", "hackernews", "news.ycombinator")
    ):
        return "community"
    if "pdf" in content_type or any(
        token in domain for token in (".gov", "skhynix.com", "sk.com.cn")
    ):
        return "official"
    return "media"


def _source_lanes(report: dict[str, Any] | None) -> tuple[list[dict[str, Any]], int]:
    replayable = [
        item
        for item in (report or {}).get("evidence_sources", [])
        if item.get("status") == "fetched" and item.get("replayable_block_count", 0) > 0
    ]
    counts = Counter(_source_category(item) for item in replayable)
    definitions = (
        ("official", "官方文档", "docs"),
        ("filings", "监管与公告", "official"),
        ("market", "市场数据", "pricing"),
        ("media", "独立媒体", "reviews"),
        ("community", "社区与开发者", "community"),
    )
    lanes = [
        {"id": key, "label": label, "count": counts[key], "icon": icon}
        for key, label, icon in definitions
        if counts[key]
    ]
    if not lanes:
        lanes = [{"id": "official", "label": "研究来源", "count": 0, "icon": "docs"}]
    return lanes, len(replayable)


def _independent_count(
    final_report: dict[str, Any] | None, controller_report: dict[str, Any] | None
) -> int:
    sources = (final_report or {}).get("sources", [])
    clusters = {
        item.get("independence_cluster")
        for item in sources
        if item.get("independence_cluster")
    }
    if clusters:
        return len(clusters)
    domains = {
        item.get("registrable_domain") or _domain(item.get("final_url"))
        for item in (controller_report or {}).get("evidence_sources", [])
        if item.get("status") == "fetched"
    }
    return len(domains - {""})


def _outcomes(
    controller_report: dict[str, Any] | None, final_report: dict[str, Any] | None
) -> list[dict[str, Any]]:
    controller_report = controller_report or {}
    final_report = final_report or {}
    publication_gate = final_report.get("publication_gate") or {}
    accepted = int(
        publication_gate.get("accepted_claim_count")
        or controller_report.get("accepted_claim_count")
        or 0
    )
    dimensions = len(controller_report.get("dimension_coverage") or [])
    unresolved = len(final_report.get("unresolved_gaps") or [])
    conflicts = len(final_report.get("contradictions_and_boundaries") or [])
    return [
        {
            "id": "facts",
            "label": "事实",
            "value": f"{accepted} 条已验证",
            "description": "通过发布门槛的可追溯事实",
            "tone": "blue",
        },
        {
            "id": "analysis",
            "label": "分析",
            "value": f"{dimensions} 个研究维度",
            "description": "按真实研究计划完成的证据归纳",
            "tone": "violet",
        },
        {
            "id": "unknown",
            "label": "未知",
            "value": f"{unresolved} 个待解问题",
            "description": "最终报告中仍明确披露的证据缺口",
            "tone": "muted",
        },
        {
            "id": "conflict",
            "label": "反证 / 冲突",
            "value": f"{conflicts} 条边界发现",
            "description": "最终报告记录的冲突、限定与反证",
            "tone": "amber",
        },
    ]


def activity_from_event(event: dict[str, Any]) -> dict[str, Any]:
    event_type = str(event["event_type"])
    payload = event.get("payload") or {}
    created_at = event.get("created_at")
    time = (
        created_at.astimezone().strftime("%H:%M")
        if isinstance(created_at, datetime)
        else "—"
    )
    kind, tone, title, body = "progress", "blue", "研究进度更新", event_type

    if event_type == "research.report.completed":
        kind, title = "verified", "研究报告已验证"
        body = f"发布状态：{payload.get('status', '已完成')}；通过 {payload.get('accepted_claim_count', 0)} 条事实。"
    elif event_type == "research.controller.completed":
        kind, title = "verified", "证据研究已完成"
        body = f"已取得 {payload.get('replayable_source_count', 0)} 个可回放来源，待处理缺口 {payload.get('blocking_gap_count', 0)} 个。"
    elif event_type == "research.fetch.completed":
        kind, title = "verified", "新增可回放来源"
        body = str(
            payload.get("url")
            or payload.get("final_url")
            or "一项来源已完成抓取与固化。"
        )
    elif event_type in {
        "research.search.failed",
        "research.controller.failed",
        "research.report.failed",
    }:
        kind, tone, title = "unknown", "violet", "研究步骤需要关注"
        body = f"{event_type}：{payload.get('error_code') or payload.get('reason') or '已记录失败原因'}"
    elif "counter" in event_type or "conflict" in event_type:
        kind, tone, title = "conflict", "amber", "反证检查已更新"
        body = str(payload.get("summary") or payload.get("status") or event_type)
    elif event_type == "research.plan.completed":
        kind, tone, title = "analysis", "violet", "研究计划已生成"
        body = f"已拆解 {payload.get('dimension_count', 0)} 个研究维度。"
    elif event_type == "research.scope.updated":
        kind, tone, title = "analysis", "violet", "研究范围已确认"
        body = (
            f"当前选择 {len(payload.get('selected_dimension_ids') or [])} 个研究维度。"
        )

    return {
        "id": f"event-{event['id']}",
        "kind": kind,
        "title": title,
        "time": time,
        "body": body,
        "source": f"审计事件：{event_type}",
        "tone": tone,
    }


def _activities(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_kinds: set[str] = set()
    for event in events:
        activity = activity_from_event(event)
        if activity["kind"] in seen_kinds and len(selected) < 2:
            continue
        selected.append(activity)
        seen_kinds.add(activity["kind"])
        if len(selected) == 3:
            break
    return selected


def _scope(
    plan: dict[str, Any] | None,
    card: dict[str, Any] | None,
    selection: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    dimensions = (plan or {}).get("dimensions") or []
    items = [
        {
            "id": item.get("id")
            or item.get("dimension_id")
            or f"dimension-{index + 1}",
            "label": item.get("title")
            or item.get("label")
            or item.get("name")
            or f"研究维度 {index + 1}",
        }
        for index, item in enumerate(dimensions)
    ]
    if not items:
        items = [
            {
                "id": f"focus-{index + 1}",
                "label": (
                    focus
                    if isinstance(focus, str)
                    else focus.get("label") or f"研究维度 {index + 1}"
                ),
            }
            for index, focus in enumerate((card or {}).get("focus_areas") or [])
        ]
    selected_ids = set(
        (selection or {}).get("selected_dimension_ids")
        or [item["id"] for item in items]
    )
    return [{**item, "selected": item["id"] in selected_ids} for item in items]


def _stage_states(store: TaskStore, task_id: UUID, status: str) -> list[dict[str, str]]:
    evidence = {
        "scope": store.artifact_kind_count(
            task_id=task_id, artifact_kind="research_scope_card"
        )
        > 0,
        "discover": store.artifact_kind_count(
            task_id=task_id, artifact_kind="research_plan"
        )
        > 0,
        "evidence": store.artifact_kind_count(
            task_id=task_id, artifact_kind="research_controller_report"
        )
        > 0,
        "counter": store.artifact_kind_count(
            task_id=task_id, artifact_kind="research_dynamic_stop_audit"
        )
        > 0,
        "verify": store.artifact_kind_count(
            task_id=task_id, artifact_kind="research_source_quality"
        )
        > 0,
        "report": store.artifact_kind_count(
            task_id=task_id, artifact_kind="final_research_report_json"
        )
        > 0,
    }
    first_incomplete = next(
        (key for key, _ in _STAGE_DEFINITIONS if not evidence[key]), None
    )
    return [
        {
            "id": key,
            "label": label,
            "state": "done"
            if evidence[key]
            else "active"
            if status == "running" and key == first_incomplete
            else "pending",
        }
        for key, label in _STAGE_DEFINITIONS
    ]


_LOCATOR_TEXT_FIELDS = frozenset({"exact_quote", "prefix", "suffix"})


def _locator_projection(locator: Any, *, public: bool) -> dict[str, Any]:
    """Keep replay coordinates visible without leaking quotation text."""
    if not isinstance(locator, dict):
        return {}
    if public:
        return dict(locator)
    return {
        key: value for key, value in locator.items() if key not in _LOCATOR_TEXT_FIELDS
    }


def _source_metadata(source: dict[str, Any] | None) -> dict[str, Any]:
    source = source or {}
    assessment = source.get("assessment") or {}
    url = source.get("url") or ""
    return {
        "source_id": source.get("source_id"),
        "url": url,
        "domain": source.get("registrable_domain") or _domain(url),
        "dimension_ids": source.get("dimension_ids") or [],
        "intents": source.get("intents") or [],
        "raw_artifact_id": source.get("raw_artifact_id"),
        "parsed_blocks_artifact_id": source.get("parsed_blocks_artifact_id"),
        "independence_cluster": source.get("independence_cluster"),
        "source_type": assessment.get("source_type"),
        "publisher_relationship": assessment.get("publisher_relationship"),
        "classification_method": assessment.get("classification_method"),
        "classification_confidence": assessment.get("classification_confidence"),
        "classification_reasons": assessment.get("reasons") or [],
    }


def _evidence_item(
    evidence: dict[str, Any],
    *,
    public: bool,
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    assessment = evidence.get("source_assessment") or {}
    source_metadata = _source_metadata(source)
    return {
        "block_id": evidence.get("block_id"),
        "raw_artifact_id": evidence.get("raw_artifact_id")
        or source_metadata.get("raw_artifact_id"),
        "locator": _locator_projection(evidence.get("locator"), public=public),
        "source_url": evidence.get("source_url"),
        "domain": _domain(evidence.get("source_url")),
        "source_metadata": source_metadata,
        "exact_quote": evidence.get("exact_quote") if public else None,
        "relation": evidence.get("relation"),
        "source_type": assessment.get("source_type"),
        "directness": assessment.get("evidence_directness"),
        "independence": assessment.get("independence"),
        "publisher_relationship": assessment.get("publisher_relationship"),
        "timeliness": assessment.get("timeliness"),
        "conflict_risk": assessment.get("conflict_risk"),
        "review_status": assessment.get("review_status"),
        "needs_review": bool(assessment.get("needs_review")),
        "classification_method": assessment.get("classification_method"),
        "classification_confidence": assessment.get("classification_confidence"),
        "classification_reasons": assessment.get("reasons") or [],
    }


def build_report_projection(store: TaskStore, task_id: UUID) -> dict[str, Any]:
    """Return the verified report with Claim -> EvidenceSpan expansion paths."""
    context = store.get_task_context(task_id)
    report = _latest(store, task_id, "final_research_report_json")
    if report is None:
        raise LookupError("final report is not available")
    public = context["sensitivity"] == "public"
    report_sources = report.get("sources") or []
    sources_by_url = {
        source.get("url"): source for source in report_sources if source.get("url")
    }
    sources_by_id = {
        str(source.get("source_id")): source
        for source in report_sources
        if source.get("source_id")
    }
    claims = []
    for claim in report.get("answer") or []:
        evidence = []
        for item in claim.get("evidence") or []:
            assessment = item.get("source_assessment") or {}
            source = sources_by_id.get(
                str(assessment.get("source_id"))
            ) or sources_by_url.get(item.get("source_url"))
            evidence.append(_evidence_item(item, public=public, source=source))
        claims.append(
            {
                "id": claim.get("claim_id"),
                "dimension_id": claim.get("dimension_id"),
                "dimension_label": claim.get("dimension_label"),
                "statement": claim.get("statement"),
                "source_language_statement": claim.get("source_language_statement"),
                "claim_type": claim.get("claim_type"),
                "confidence": claim.get("confidence"),
                "counter_review_decision": claim.get("counter_review_decision"),
                "qualifiers": claim.get("qualifiers") or [],
                "evidence": evidence,
                "evidence_count": len(evidence),
                "independent_domain_count": len(
                    {item["domain"] for item in evidence if item["domain"]}
                ),
            }
        )
    return {
        "task_id": str(task_id),
        "question": context["title"] or report.get("question"),
        "status": report.get("status"),
        "as_of": report.get("as_of"),
        "generated_at": report.get("generated_at"),
        "publication_gate": report.get("publication_gate") or {},
        "claims": claims,
        "claim_count": len(claims),
        "contradictions": report.get("contradictions_and_boundaries") or [],
        "unresolved_gaps": report.get("unresolved_gaps") or [],
        "methodology": report.get("methodology") or [],
        "sources": [_source_metadata(source) for source in report_sources],
        "source_count": len(report_sources),
        "markdown_available": store.artifact_kind_count(
            task_id=task_id, artifact_kind="final_research_report_markdown"
        )
        > 0,
    }


def build_evidence_library(store: TaskStore, task_id: UUID) -> dict[str, Any]:
    """Return source quality metadata plus the claims and quotations each source supports."""
    context = store.get_task_context(task_id)
    report = _latest(store, task_id, "final_research_report_json")
    if report is None:
        raise LookupError("final report is not available")
    public = context["sensitivity"] == "public"
    evidence_by_url: dict[str, dict[str, Any]] = {}
    for claim in report.get("answer") or []:
        for evidence in claim.get("evidence") or []:
            url = evidence.get("source_url")
            if not url:
                continue
            item = evidence_by_url.setdefault(
                url,
                {"claim_ids": [], "quotes": [], "block_ids": [], "evidence_spans": []},
            )
            if claim.get("claim_id") not in item["claim_ids"]:
                item["claim_ids"].append(claim.get("claim_id"))
            if (
                evidence.get("block_id")
                and evidence.get("block_id") not in item["block_ids"]
            ):
                item["block_ids"].append(evidence.get("block_id"))
            if (
                public
                and evidence.get("exact_quote")
                and evidence.get("exact_quote") not in item["quotes"]
            ):
                item["quotes"].append(evidence.get("exact_quote"))
            item["evidence_spans"].append(
                {
                    "claim_id": claim.get("claim_id"),
                    "block_id": evidence.get("block_id"),
                    "raw_artifact_id": evidence.get("raw_artifact_id"),
                    "relation": evidence.get("relation"),
                    "locator": _locator_projection(
                        evidence.get("locator"), public=public
                    ),
                    "exact_quote": evidence.get("exact_quote") if public else None,
                }
            )

    items = []
    type_counts: Counter[str] = Counter()
    conflict_counts: Counter[str] = Counter()
    review_counts: Counter[str] = Counter()
    for index, source in enumerate(report.get("sources") or []):
        assessment = source.get("assessment") or {}
        source_type = assessment.get("source_type") or "unknown"
        type_counts[source_type] += 1
        conflict_risk = assessment.get("conflict_risk") or "unknown"
        review_status = assessment.get("review_status") or "unreviewed"
        conflict_counts[conflict_risk] += 1
        review_counts[
            "needs_review" if assessment.get("needs_review") else review_status
        ] += 1
        url = source.get("url") or ""
        linked = evidence_by_url.get(
            url,
            {"claim_ids": [], "quotes": [], "block_ids": [], "evidence_spans": []},
        )
        metadata = _source_metadata(source)
        items.append(
            {
                "id": source.get("source_id") or f"source-{index + 1}",
                "url": url,
                "domain": source.get("registrable_domain") or _domain(url),
                "dimension_ids": source.get("dimension_ids") or [],
                "intents": source.get("intents") or [],
                "source_type": source_type,
                "directness": assessment.get("evidence_directness"),
                "independence": assessment.get("independence"),
                "publisher_relationship": assessment.get("publisher_relationship"),
                "timeliness": assessment.get("timeliness"),
                "conflict_risk": conflict_risk,
                "review_status": review_status,
                "needs_review": bool(assessment.get("needs_review")),
                "classification_method": assessment.get("classification_method"),
                "classification_confidence": assessment.get(
                    "classification_confidence"
                ),
                "classification_reasons": assessment.get("reasons") or [],
                "raw_artifact_id": source.get("raw_artifact_id"),
                "parsed_blocks_artifact_id": source.get("parsed_blocks_artifact_id"),
                "independence_cluster": source.get("independence_cluster"),
                "source_metadata": metadata,
                "claim_ids": linked["claim_ids"],
                "claim_count": len(linked["claim_ids"]),
                "block_ids": linked["block_ids"],
                "block_count": len(linked["block_ids"]),
                "evidence_spans": linked["evidence_spans"],
                "quotes": linked["quotes"][:3],
            }
        )
    return {
        "task_id": str(task_id),
        "total": len(items),
        "linked_to_claims": sum(bool(item["claim_count"]) for item in items),
        "needs_review_count": sum(bool(item["needs_review"]) for item in items),
        "type_counts": dict(sorted(type_counts.items())),
        "conflict_counts": dict(sorted(conflict_counts.items())),
        "review_counts": dict(sorted(review_counts.items())),
        "sources": items,
    }


def build_research_projection(store: TaskStore, task_id: UUID) -> dict[str, Any]:
    context = store.get_task_context(task_id)
    controller_report = _latest(store, task_id, "research_controller_report")
    final_report = _latest(store, task_id, "final_research_report_json")
    plan = _latest(store, task_id, "research_plan")
    card = _latest(store, task_id, "research_scope_card")
    selection = _latest(store, task_id, "research_scope_selection")
    events = _event_rows(store, task_id)
    sources, total_sources = _source_lanes(controller_report)
    workspace_capabilities = store.task_workspace_capabilities(task_id)
    status = str(context["status"])
    scope_ready = card is not None
    scope_confirmed = bool(
        card
        and (
            "scope_card:user_confirmed" in (card.get("scope_decisions") or [])
            or store.artifact_kind_count(
                task_id=task_id,
                artifact_kind="research_controller_report",
            )
            > 0
        )
    )
    latest_event = events[0] if events else None
    status_label = _STATUS_LABELS.get(status, status)
    if status == "review" and scope_ready and not scope_confirmed:
        status_label = "等待范围确认"
    as_of = (
        (final_report or {}).get("as_of")
        or (plan or {}).get("as_of")
        or context.get("policy", {}).get("as_of")
        or context["created_at"].date().isoformat()
    )
    return {
        "task_id": str(task_id),
        "question": (card or {}).get("original_question")
        or context["title"]
        or (controller_report or {}).get("question"),
        "run_state": status,
        "status_label": status_label,
        "summary": {
            "total_sources": total_sources,
            "independent_sources": _independent_count(final_report, controller_report),
            "as_of": str(as_of),
        },
        "sources": sources,
        "outcomes": _outcomes(controller_report, final_report),
        "activities": _activities(events),
        "stages": _stage_states(store, task_id, status),
        "scope": _scope(plan, card, selection),
        "scope_card": {
            "status": (card or {}).get("status"),
            "safe_to_proceed": bool((card or {}).get("safe_to_proceed")),
            "confirmation_reasons": (card or {}).get("confirmation_reasons") or [],
            "revision_count": max(
                0,
                store.artifact_kind_count(
                    task_id=task_id,
                    artifact_kind="research_scope_card",
                )
                - 1,
            ),
            "confirmed": scope_confirmed,
        },
        "heartbeat": {
            "event_type": latest_event.get("event_type") if latest_event else None,
            "updated_at": (
                latest_event["created_at"].isoformat()
                if latest_event and isinstance(latest_event.get("created_at"), datetime)
                else None
            ),
            "active_phase": next(
                (
                    stage["id"]
                    for stage in _stage_states(store, task_id, status)
                    if stage["state"] == "active"
                ),
                "scope"
                if status == "review" and scope_ready and not scope_confirmed
                else None,
            ),
        },
        "capabilities": {
            "can_pause": False,
            "can_resume": False,
            "can_edit_scope": status in {"review", "failed"} and scope_ready,
            "can_start_research": (
                status in {"review", "failed"}
                and scope_ready
                and (not scope_confirmed or status == "failed")
            ),
            "has_scope_card": scope_ready,
            "scope_confirmation_required": status == "review"
            and scope_ready
            and not scope_confirmed,
            "has_report": final_report is not None,
            "has_evidence": final_report is not None,
            "has_updates": bool(events),
            **workspace_capabilities,
        },
    }
