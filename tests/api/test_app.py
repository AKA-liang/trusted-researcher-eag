from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID

import httpx

from trusted_researcher.api import app as app_module


TASK_ID = UUID("11111111-2222-3333-4444-555555555555")


class FakeStore:
    def __init__(self) -> None:
        self.status = "created"
        self.artifacts: dict[str, list[dict[str, object]]] = {}
        self.events: list[tuple[str, dict[str, object]]] = []

    def create_task(self, **_: object) -> UUID:
        return TASK_ID

    def list_task_contexts(self, *, limit: int) -> list[dict[str, object]]:
        assert limit == 50
        return [
            {
                "task_id": TASK_ID,
                "title": "核验新的研究问题",
                "status": "running",
                "sensitivity": "public",
                "policy": {"as_of": "2026-07-23"},
                "created_at": datetime(2026, 7, 23, 4, 0, tzinfo=UTC),
                "completed_at": None,
                "has_scope_card": True,
                "has_report": False,
            }
        ]

    def get_task_context(self, task_id: UUID) -> dict[str, object]:
        assert task_id == TASK_ID
        return {"title": "核验新的研究问题", "sensitivity": "public"}

    def get_task_context(self, task_id: UUID) -> dict[str, object]:
        assert task_id == TASK_ID
        return {
            "title": "验证新的研究问题",
            "task_type": "question_driven_research",
            "status": self.status,
            "sensitivity": "public",
            "created_by": "frontend-local",
            "policy": {"as_of": "2026-07-23", "research_started": False},
            "created_at": datetime(2026, 7, 23, 4, 0, tzinfo=UTC),
        }

    def set_task_status(self, task_id: UUID, status: str) -> None:
        assert task_id == TASK_ID
        self.status = status

    def save_json(self, *, artifact_kind: str, value: dict[str, object], **_: object):
        self.artifacts.setdefault(artifact_kind, []).append(value)
        return TASK_ID, "object-key", "sha256"

    def load_json_artifacts(self, task_id: UUID, artifact_kind: str):
        assert task_id == TASK_ID
        return self.artifacts.get(artifact_kind, [])

    def artifact_kind_count(self, *, task_id: UUID, artifact_kind: str) -> int:
        assert task_id == TASK_ID
        return len(self.artifacts.get(artifact_kind, []))

    def latest_task_failure(self, task_id: UUID) -> dict[str, object] | None:
        assert task_id == TASK_ID
        return None

    def list_recoverable_intakes(self, *, limit: int) -> list[dict[str, object]]:
        assert limit == 1000
        return []

    def append_event(
        self,
        task_id: UUID,
        event_type: str,
        _actor_id: str,
        payload: dict[str, object],
    ) -> None:
        assert task_id == TASK_ID
        self.events.append((event_type, payload))

    def get_task_data_catalog(self, task_id: UUID) -> list[dict[str, object]]:
        assert task_id == TASK_ID
        return [
            {
                "dataset_id": str(TASK_ID),
                "logical_name": "evidence_blocks",
                "dataset_kind": "evidence_blocks",
                "version": 2,
                "row_count": 1,
                "status": "ready",
            }
        ]

    def query_task_dataset_records(self, **kwargs: object) -> dict[str, object]:
        assert kwargs["task_id"] == TASK_ID
        assert kwargs["logical_name"] == "evidence_blocks"
        assert kwargs["version"] == 2
        return {
            "logical_name": "evidence_blocks",
            "version": 2,
            "row_count": 1,
            "records": [{"record_key": "B01", "record": {"text": "证据"}}],
        }

    def get_task_analysis(self, task_id: UUID) -> dict[str, object]:
        assert task_id == TASK_ID
        return {
            "plans": [
                {
                    "plan_id": str(TASK_ID),
                    "version": 1,
                    "status": "completed",
                    "plan": {"steps": []},
                }
            ],
            "runs": [],
        }

    def close(self) -> None:
        return None


def install_fake_store(monkeypatch) -> FakeStore:
    store = FakeStore()

    @contextmanager
    def fake_open_store():
        yield store

    monkeypatch.setattr(app_module, "open_store", fake_open_store)
    monkeypatch.setattr(
        app_module,
        "build_research_projection",
        lambda _store, task_id: {
            "task_id": str(task_id),
            "question": "核验新的研究问题",
            "run_state": "created",
            "scope": [],
        },
    )
    return store


def scope_card_payload() -> dict[str, object]:
    return {
        "schema_version": "0.1.0",
        "original_question": "研究一个公开事实",
        "normalized_question": "核验主体、时间、事实、反证与最新进展。",
        "title": "公开事实研究",
        "as_of": "2026-07-23",
        "language": "zh-CN",
        "entities": [
            {
                "mention": "示例主体",
                "selected_name": "示例主体",
                "entity_type": "company",
                "identifiers": {},
                "aliases": [],
                "candidate_official_domains": [],
                "confidence": 1,
                "resolution_status": "user_explicit",
                "alternatives": [],
                "rationale": "用户明确指定研究主体。",
            }
        ],
        "time_scope": {
            "as_of": "2026-07-23",
            "lookback_start": "2025-07-23",
            "lookback_description": "回看最近十二个月。",
            "forecast_horizon_months": None,
            "rationale": "覆盖近期变化。",
        },
        "focus_areas": [
            {
                "label": "事实核验",
                "objective": "核验关键事实与完整原文。",
                "importance": "critical",
                "source_needs": ["官方资料"],
            },
            {
                "label": "反证检查",
                "objective": "寻找限制条件和相反证据。",
                "importance": "high",
                "source_needs": ["独立来源"],
            },
        ],
        "assumptions": [],
        "ambiguities": [],
        "conditioned_events": [],
        "status": "ready",
        "safe_to_proceed": True,
        "confirmation_reasons": [],
        "scope_decisions": [],
        "provider": "deepseek",
        "model": "deepseek-v4-pro",
        "response_repairs": [],
        "generated_at": "2026-07-23T04:00:00Z",
    }


def test_create_task_schedules_intake_only_with_reserved_task_id(monkeypatch) -> None:
    install_fake_store(monkeypatch)
    calls: list[dict[str, object]] = []
    research_calls: list[dict[str, object]] = []

    async def fake_runner(question: str, **kwargs: object) -> None:
        calls.append({"question": question, **kwargs})

    async def fake_research(scope_card: object, **kwargs: object) -> None:
        research_calls.append({"scope_card": scope_card, **kwargs})

    application = app_module.create_app(
        intake_runner=fake_runner,
        research_runner=fake_research,
    )

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/research/tasks",
                json={
                    "question": "核验新的研究问题",
                    "as_of": "2026-07-23",
                    "sensitivity": "public",
                },
            )
            await asyncio.sleep(0)
            return response

    response = asyncio.run(exercise())

    assert response.status_code == 201
    assert response.json()["projection"]["task_id"] == str(TASK_ID)
    assert calls == [
        {
            "question": "核验新的研究问题",
            "as_of": datetime(2026, 7, 23).date(),
            "sensitivity": "public",
            "created_by": "frontend-local",
            "task_id": TASK_ID,
        }
    ]
    assert research_calls == []


def test_create_task_surfaces_background_intake_failure(monkeypatch) -> None:
    store = install_fake_store(monkeypatch)

    async def failing_intake(_question: str, **_kwargs: object) -> None:
        raise RuntimeError("intake worker crashed before controller setup")

    application = app_module.create_app(intake_runner=failing_intake)

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/research/tasks",
                json={"question": "验证后台失败不会无限等待"},
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return response

    response = asyncio.run(exercise())

    assert response.status_code == 201
    assert store.status == "failed"
    failure = next(
        payload
        for event_type, payload in store.events
        if event_type == "research.intake.background_failed"
    )
    assert failure["error_type"] == "RuntimeError"
    assert "intake worker crashed" in str(failure["error_message"])


def test_stalled_scope_intake_can_be_retried(monkeypatch) -> None:
    store = install_fake_store(monkeypatch)
    calls: list[dict[str, object]] = []

    async def fake_intake(question: str, **kwargs: object) -> None:
        calls.append({"question": question, **kwargs})

    application = app_module.create_app(intake_runner=fake_intake)

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/research/tasks/{TASK_ID}/scope/retry"
            )
            await asyncio.sleep(0)
            return response

    response = asyncio.run(exercise())

    assert response.status_code == 202
    assert response.json()["accepted"] is True
    assert store.status == "intake"
    assert calls[0]["question"] == "验证新的研究问题"
    assert any(
        event_type == "research.intake.retry_queued"
        for event_type, _payload in store.events
    )


def test_scope_update_reports_that_intake_is_still_generating(monkeypatch) -> None:
    store = install_fake_store(monkeypatch)
    store.status = "intake"
    application = app_module.create_app()

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.patch(
                f"/api/v1/research/tasks/{TASK_ID}/scope",
                json={"scope_card": scope_card_payload()},
            )

    response = asyncio.run(exercise())

    assert response.status_code == 409
    assert response.json()["detail"] == "范围卡仍在生成，完成后才能修改或开始研究"


def test_start_requires_scope_confirmation_and_then_schedules_research(monkeypatch) -> None:
    store = install_fake_store(monkeypatch)
    store.status = "review"
    store.artifacts["research_scope_card"] = [scope_card_payload()]
    calls: list[dict[str, object]] = []

    async def fake_runner(scope_card: object, **kwargs: object) -> None:
        calls.append({"scope_card": scope_card, **kwargs})

    application = app_module.create_app(research_runner=fake_runner)

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/research/tasks/{TASK_ID}/start",
                json={},
            )
            await asyncio.sleep(0)
            return response

    response = asyncio.run(exercise())

    assert response.status_code == 202
    assert response.json()["accepted"] is True
    assert len(calls) == 1
    assert calls[0]["task_id"] == TASK_ID
    assert calls[0]["scope_card"].original_question == "研究一个公开事实"


def test_create_task_accepts_explicit_scoped_browser_session(
    monkeypatch, tmp_path
) -> None:
    store = install_fake_store(monkeypatch)
    state = tmp_path / "x-session.json"
    state.write_text('{"cookies":[],"origins":[]}', encoding="utf-8")
    monkeypatch.setenv("TR_BROWSER_SESSION_DIR", str(tmp_path))
    calls: list[dict[str, object]] = []

    async def fake_runner(question: str, **kwargs: object) -> None:
        calls.append({"question": question, **kwargs})

    application = app_module.create_app(intake_runner=fake_runner)

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/research/tasks",
                json={
                    "question": "Inspect an owner-authorized X account",
                    "as_of": "2026-07-23",
                    "owner_authorized": True,
                    "browser_session_grants": [
                        {
                            "domain": "x.com",
                            "session_file": "x-session.json",
                            "url_pattern": "^https://x\\.com/",
                        }
                    ],
                },
            )
            await asyncio.sleep(0)
            return response

    response = asyncio.run(exercise())

    assert response.status_code == 201
    assert calls[0]["owner_authorized"] is True
    assert "interactive_browser_rules" not in calls[0]
    rules = store.artifacts["research_browser_session_grants"][0]["rules"]
    assert len(rules) == 1
    assert rules[0]["domain"] == "x.com"
    assert rules[0]["steps"] == []
    assert rules[0]["storage_state_path"] == str(state.resolve())


def test_browser_session_requires_owner_authorization(monkeypatch) -> None:
    install_fake_store(monkeypatch)
    application = app_module.create_app(research_runner=lambda **_: None)

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/api/v1/research/tasks",
                json={
                    "question": "Inspect a session-gated public page",
                    "browser_session_grants": [
                        {"domain": "example.com", "session_file": "session.json"}
                    ],
                },
            )

    response = asyncio.run(exercise())
    assert response.status_code == 422
    assert "owner_authorized" in response.json()["detail"]


def test_task_list_exposes_recent_task_metadata(monkeypatch) -> None:
    install_fake_store(monkeypatch)
    application = app_module.create_app(research_runner=lambda **_: None)

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/v1/research/tasks?limit=50")

    response = asyncio.run(exercise())

    assert response.status_code == 200
    assert response.json()["tasks"] == [
        {
            "task_id": str(TASK_ID),
            "question": "核验新的研究问题",
            "run_state": "running",
            "sensitivity": "public",
            "as_of": "2026-07-23",
            "created_at": "2026-07-23T04:00:00Z",
            "completed_at": None,
            "task_kind": "research",
            "status_label": "正在交叉验证",
            "has_scope_card": True,
            "has_report": False,
            "scope_confirmation_required": False,
        }
    ]


def test_task_list_distinguishes_scope_review_from_report_review(monkeypatch) -> None:
    store = install_fake_store(monkeypatch)
    original_list_task_contexts = store.list_task_contexts

    def reviewed_task(*, limit: int) -> list[dict[str, object]]:
        task = original_list_task_contexts(limit=limit)[0]
        return [
            {
                **task,
                "status": "review",
                "has_report": True,
            }
        ]

    store.list_task_contexts = reviewed_task  # type: ignore[method-assign]
    application = app_module.create_app(research_runner=lambda **_: None)

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/v1/research/tasks?limit=50")

    response = asyncio.run(exercise())
    task = response.json()["tasks"][0]

    assert response.status_code == 200
    assert task["run_state"] == "review"
    assert task["status_label"] == "等待研究员复核"
    assert task["has_report"] is True
    assert task["scope_confirmation_required"] is False


def test_task_workspace_endpoints_expose_catalog_records_and_analysis(
    monkeypatch,
) -> None:
    install_fake_store(monkeypatch)
    application = app_module.create_app(research_runner=lambda **_: None)

    async def exercise() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return [
                await client.get(f"/api/v1/research/tasks/{TASK_ID}/data"),
                await client.get(
                    f"/api/v1/research/tasks/{TASK_ID}/data/evidence_blocks",
                    params={"version": 2, "limit": 25, "offset": 0},
                ),
                await client.get(f"/api/v1/research/tasks/{TASK_ID}/analysis"),
            ]

    catalog, records, analysis = asyncio.run(exercise())

    assert catalog.status_code == 200
    assert catalog.json()["datasets"][0]["logical_name"] == "evidence_blocks"
    assert records.status_code == 200
    assert records.json()["dataset"]["records"][0]["record"]["text"] == "证据"
    assert analysis.status_code == 200
    assert analysis.json()["analysis"]["plans"][0]["status"] == "completed"
