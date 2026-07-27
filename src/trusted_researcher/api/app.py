"""FastAPI service exposing task projections and append-only live events."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from trusted_researcher.environment import load_env_file
from trusted_researcher.knowledge_wiki import (
    WikiSnapshot,
    assess_wiki_sufficiency,
    follow_wiki_links,
    search_wiki,
)
from trusted_researcher.research_controller.controller import (
    prepare_question_intake,
    run_confirmed_question,
)
from trusted_researcher.research_controller.contracts import InteractiveBrowserRule
from trusted_researcher.research_controller.intake import ResearchScopeCard, confirm_scope_card
from trusted_researcher.task_store import TaskStore

from .projection import (
    build_event_timeline,
    build_evidence_library,
    build_report_projection,
    build_research_projection,
    events_after,
    latest_event_id,
)


load_env_file(Path(".env"))


class BrowserSessionGrant(BaseModel):
    domain: str = Field(min_length=1, max_length=253)
    session_file: str = Field(
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*\.json$",
    )
    url_pattern: str = Field(default=".*", min_length=1, max_length=500)

    @field_validator("domain")
    @classmethod
    def normalize_domain(cls, value: str) -> str:
        return value.strip().casefold().lstrip(".").rstrip(".")


class TaskCreate(BaseModel):
    question: str = Field(min_length=3, max_length=4000)
    as_of: date = Field(default_factory=date.today)
    sensitivity: str = "public"
    created_by: str = "frontend-local"
    task_kind: str = "research"
    owner_authorized: bool = False
    browser_session_grants: list[BrowserSessionGrant] = Field(
        default_factory=list,
        max_length=10,
    )

    @field_validator("task_kind")
    @classmethod
    def validate_task_kind(cls, value: str) -> str:
        normalized = value.strip().casefold()
        if normalized not in {"research", "test"}:
            raise ValueError("task_kind must be research or test")
        return normalized


class ResearchCommand(BaseModel):
    command: str


class ScopeUpdate(BaseModel):
    scope_card: ResearchScopeCard


class DimensionScopeUpdate(BaseModel):
    selected_dimension_ids: list[str] = Field(min_length=1, max_length=20)


class ResearchStart(BaseModel):
    owner_authorized: bool = False
    browser_session_grants: list[BrowserSessionGrant] = Field(
        default_factory=list,
        max_length=10,
    )


@contextmanager
def open_store() -> Iterator[TaskStore]:
    store = TaskStore()
    try:
        yield store
    finally:
        store.close()


def _projection(task_id: UUID) -> dict[str, Any]:
    try:
        with open_store() as store:
            return build_research_projection(store, task_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="研究任务不存在") from error


ResearchRunner = Callable[..., Awaitable[Any]]


def _interactive_browser_rules(
    grants: list[BrowserSessionGrant],
    *,
    owner_authorized: bool,
) -> list[InteractiveBrowserRule]:
    if grants and not owner_authorized:
        raise HTTPException(
            status_code=422,
            detail="browser_session_grants require owner_authorized=true",
        )
    rules: list[InteractiveBrowserRule] = []
    if not grants:
        return rules
    session_root = Path(os.environ.get("TR_BROWSER_SESSION_DIR", "browser-sessions")).resolve()
    for grant in grants:
        state_path = (session_root / grant.session_file).resolve()
        if not state_path.is_relative_to(session_root):
            raise HTTPException(
                status_code=422,
                detail="browser session file is outside TR_BROWSER_SESSION_DIR",
            )
        if not state_path.is_file():
            raise HTTPException(
                status_code=422,
                detail=f"browser session file is unavailable: {grant.session_file}",
            )
        if state_path.stat().st_size > 10_000_000:
            raise HTTPException(
                status_code=422,
                detail=f"browser session file is too large: {grant.session_file}",
            )
        try:
            state_payload = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise HTTPException(
                status_code=422,
                detail=f"browser session file is invalid: {grant.session_file}",
            ) from error
        if (
            not isinstance(state_payload, dict)
            or not isinstance(state_payload.get("cookies", []), list)
            or not isinstance(state_payload.get("origins", []), list)
        ):
            raise HTTPException(
                status_code=422,
                detail=f"browser session file has an invalid storage-state shape: {grant.session_file}",
            )
        rules.append(
            InteractiveBrowserRule(
                domain=grant.domain,
                url_pattern=grant.url_pattern,
                storage_state_path=str(state_path),
            )
        )
    return rules


def create_app(
    *,
    intake_runner: ResearchRunner | None = None,
    research_runner: ResearchRunner | None = None,
) -> FastAPI:
    intake = intake_runner or prepare_question_intake
    runner = research_runner or run_confirmed_question
    active_jobs: dict[UUID, asyncio.Task[Any]] = {}

    def finish_job(task_id: UUID, phase: str, job: asyncio.Task[Any]) -> None:
        active_jobs.pop(task_id, None)
        try:
            job.result()
        except asyncio.CancelledError:
            # Shutdown cancellation remains recoverable from the persisted intake.
            return
        except Exception as error:
            # Controllers normally persist their own failure. This catches errors
            # raised before controller setup so jobs never disappear silently.
            try:
                with open_store() as store:
                    context = store.get_task_context(task_id)
                    if context["status"] != "failed":
                        store.set_task_status(task_id, "failed")
                        store.append_event(
                            task_id,
                            f"research.{phase}.background_failed",
                            "research-api",
                            {
                                "error_code": getattr(
                                    error, "code", type(error).__name__
                                ),
                                "error_type": type(error).__name__,
                                "error_message": str(error)[:800],
                            },
                        )
            except Exception:
                pass
            return

    def schedule_intake(
        *,
        task_id: UUID,
        question: str,
        as_of: date,
        sensitivity: str,
        created_by: str,
        owner_authorized: bool = False,
    ) -> asyncio.Task[Any]:
        intake_kwargs: dict[str, Any] = {
            "as_of": as_of,
            "sensitivity": sensitivity,
            "created_by": created_by,
            "task_id": task_id,
        }
        if owner_authorized:
            intake_kwargs["owner_authorized"] = True
        job = asyncio.create_task(
            intake(question, **intake_kwargs),
            name=f"research-intake-{task_id}",
        )
        active_jobs[task_id] = job
        job.add_done_callback(
            lambda finished, current_task_id=task_id: finish_job(
                current_task_id, "intake", finished
            )
        )
        return job

    async def recover_interrupted_intakes() -> None:
        """Resume persisted intake jobs after an API reload or restart."""

        with open_store() as store:
            recoverable = store.list_recoverable_intakes(limit=1000)
            for item in recoverable:
                policy = item["policy"]
                request = policy.get("intake_request") or {}
                raw_as_of = request.get("as_of") or policy.get("as_of")
                try:
                    intake_as_of = date.fromisoformat(str(raw_as_of))
                except (TypeError, ValueError):
                    intake_as_of = date.today()
                store.set_task_status(item["task_id"], "intake")
                store.append_event(
                    item["task_id"],
                    "research.intake.recovered",
                    "research-api",
                    {
                        "reason": "api_startup_recovery",
                        "research_started": False,
                    },
                )
                schedule_intake(
                    task_id=item["task_id"],
                    question=str(request.get("question") or item["title"]),
                    as_of=intake_as_of,
                    sensitivity=item["sensitivity"],
                    created_by=item["created_by"],
                    owner_authorized=bool(request.get("owner_authorized")),
                )

    @asynccontextmanager
    async def lifespan(_application: FastAPI):
        await recover_interrupted_intakes()
        try:
            yield
        finally:
            jobs = list(active_jobs.values())
            for job in jobs:
                job.cancel()
            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)

    application = FastAPI(
        title="Trusted Researcher API",
        version="0.2.0",
        lifespan=lifespan,
    )
    origins = os.environ.get(
        "TR_API_ALLOWED_ORIGINS",
        "http://127.0.0.1:4173,http://localhost:4173,http://127.0.0.1:5173,http://localhost:5173",
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[item.strip() for item in origins.split(",") if item.strip()],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
        allow_headers=["*"],
    )

    @application.get("/health")
    def health() -> dict[str, str]:
        try:
            with open_store() as store:
                with store.database.cursor() as cursor:
                    cursor.execute("SELECT 1").fetchone()
        except Exception as error:
            raise HTTPException(status_code=503, detail="研究存储不可用") from error
        return {"status": "ok"}

    @application.get("/api/v1/research/tasks")
    def list_tasks(limit: int = 20) -> dict[str, Any]:
        with open_store() as store:
            tasks = store.list_task_contexts(limit=max(1, min(limit, 100)))
        def task_kind(task: dict[str, Any]) -> str:
            explicit = str(task["policy"].get("task_kind") or "").casefold()
            if explicit in {"research", "test"}:
                return explicit
            fingerprint = " ".join(
                (
                    str(task.get("created_by") or ""),
                    str(task.get("task_type") or ""),
                    str(task.get("title") or ""),
                )
            ).casefold()
            test_markers = (
                "pytest",
                "qa-",
                "[test]",
                "test_",
                " smoke",
                " validation",
                " acceptance",
                " e2e",
                " integration",
                " calibration",
            )
            return "test" if any(token in fingerprint for token in test_markers) else "research"

        def task_status_label(task: dict[str, Any]) -> str:
            if task["status"] == "review" and task["has_report"]:
                return "等待研究员复核"
            if task["status"] == "review":
                return "等待范围确认"
            return {
                "created": "等待开始",
                "queued": "等待开始",
                "intake": "正在解析研究范围",
                "running": "正在交叉验证",
                "paused": "研究已暂停",
                "completed": "研究已完成",
                "failed": "研究运行失败",
                "archived": "研究已归档",
            }.get(task["status"], task["status"])

        return {
            "tasks": [
                {
                    "task_id": str(task["task_id"]),
                    "question": task["title"],
                    "run_state": task["status"],
                    "sensitivity": task["sensitivity"],
                    "as_of": task["policy"].get("as_of"),
                    "created_at": task["created_at"],
                    "completed_at": task["completed_at"],
                    "task_kind": task_kind(task),
                    "status_label": task_status_label(task),
                    "has_scope_card": task["has_scope_card"],
                    "has_report": task["has_report"],
                    "scope_confirmation_required": (
                        task["status"] == "review" and not task["has_report"]
                    ),
                }
                for task in tasks
            ]
        }

    @application.post("/api/v1/research/tasks", status_code=status.HTTP_201_CREATED)
    async def create_task(input: TaskCreate) -> dict[str, Any]:
        session_rules = _interactive_browser_rules(
            input.browser_session_grants,
            owner_authorized=input.owner_authorized,
        )
        if input.sensitivity not in {"public", "internal", "confidential", "restricted"}:
            raise HTTPException(status_code=422, detail="不支持的敏感级别")
        with open_store() as store:
            task_id = store.create_task(
                title=input.question[:200],
                task_type="question_driven_research",
                sensitivity=input.sensitivity,
                created_by=input.created_by,
                policy={
                    "as_of": input.as_of.isoformat(),
                    "public_sources_only": input.sensitivity == "public",
                    "snippet_is_evidence": False,
                    "created_via": "frontend_api",
                    "workflow": "two_phase_scope_confirmation",
                    "research_started": False,
                    "task_kind": input.task_kind,
                    "intake_request": {
                        "question": input.question,
                        "as_of": input.as_of.isoformat(),
                        "owner_authorized": input.owner_authorized,
                    },
                },
            )
            if session_rules:
                store.save_json(
                    task_id=task_id,
                    artifact_kind="research_browser_session_grants",
                    filename="research-browser-session-grants.json",
                    value={
                        "owner_authorized": True,
                        "rules": [rule.model_dump(mode="json") for rule in session_rules],
                    },
                    sensitivity=input.sensitivity,
                )
            store.set_task_status(task_id, "intake")
            store.append_event(
                task_id,
                "research.intake.queued",
                "research-api",
                {"phase": "scope_preparation", "research_started": False},
            )
            projection = build_research_projection(store, task_id)
        schedule_intake(
            task_id=task_id,
            question=input.question,
            as_of=input.as_of,
            sensitivity=input.sensitivity,
            created_by=input.created_by,
            owner_authorized=input.owner_authorized,
        )
        return {"projection": projection}

    @application.get("/api/v1/research/tasks/{task_id}/scope")
    def get_scope(task_id: UUID) -> dict[str, Any]:
        try:
            with open_store() as store:
                context = store.get_task_context(task_id)
                cards = store.load_json_artifacts(task_id, "research_scope_card")
                return {
                    "task_id": str(task_id),
                    "run_state": context["status"],
                    "scope_card": cards[-1] if cards else None,
                    "revision_count": max(0, len(cards) - 1),
                    "research_started": store.artifact_kind_count(
                        task_id=task_id,
                        artifact_kind="research_controller_report",
                    )
                    > 0,
                    "failure": store.latest_task_failure(task_id),
                }
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error

    @application.post(
        "/api/v1/research/tasks/{task_id}/scope/retry",
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def retry_scope_intake(task_id: UUID) -> dict[str, Any]:
        if task_id in active_jobs:
            raise HTTPException(status_code=409, detail="需求理解仍在运行")
        try:
            with open_store() as store:
                context = store.get_task_context(task_id)
                if context["status"] not in {"created", "intake", "failed"}:
                    raise HTTPException(
                        status_code=409,
                        detail="当前任务状态不允许重新生成范围卡",
                    )
                if store.artifact_kind_count(
                    task_id=task_id, artifact_kind="research_scope_card"
                ):
                    raise HTTPException(status_code=409, detail="范围卡已经生成")
                policy = context["policy"]
                request = policy.get("intake_request") or {}
                raw_as_of = request.get("as_of") or policy.get("as_of")
                try:
                    intake_as_of = date.fromisoformat(str(raw_as_of))
                except (TypeError, ValueError):
                    intake_as_of = date.today()
                store.set_task_status(task_id, "intake")
                store.append_event(
                    task_id,
                    "research.intake.retry_queued",
                    context["created_by"],
                    {"research_started": False},
                )
            schedule_intake(
                task_id=task_id,
                question=str(request.get("question") or context["title"]),
                as_of=intake_as_of,
                sensitivity=context["sensitivity"],
                created_by=context["created_by"],
                owner_authorized=bool(request.get("owner_authorized")),
            )
            return {"accepted": True, "task_id": str(task_id)}
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error

    @application.patch("/api/v1/research/tasks/{task_id}/scope")
    def update_scope_card(task_id: UUID, input: ScopeUpdate) -> dict[str, Any]:
        try:
            with open_store() as store:
                context = store.get_task_context(task_id)
                if context["status"] not in {"review", "failed"}:
                    if context["status"] in {"created", "queued", "intake"}:
                        detail = "范围卡仍在生成，完成后才能修改或开始研究"
                    else:
                        detail = "研究已经开始，不能再修改启动前的范围卡"
                    raise HTTPException(
                        status_code=409,
                        detail=detail,
                    )
                previous_cards = store.load_json_artifacts(task_id, "research_scope_card")
                if not previous_cards:
                    raise HTTPException(status_code=409, detail="范围卡尚未生成")
                if input.scope_card.original_question != previous_cards[0].get("original_question"):
                    raise HTTPException(status_code=422, detail="不能修改原始问题审计记录")
                revision_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind="research_scope_card",
                    filename=f"research-scope-card-revision-{len(previous_cards)}.json",
                    value=input.scope_card.model_dump(mode="json"),
                    sensitivity=context["sensitivity"],
                )
                store.append_event(
                    task_id,
                    "research.scope.revised",
                    context["created_by"],
                    {
                        "revision": len(previous_cards),
                        "artifact_id": str(revision_id),
                        "safe_to_proceed": input.scope_card.safe_to_proceed,
                        "status": input.scope_card.status,
                    },
                )
                return {
                    "projection": build_research_projection(store, task_id),
                    "scope_card": input.scope_card.model_dump(mode="json"),
                    "revision_count": len(previous_cards),
                }
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error

    @application.post(
        "/api/v1/research/tasks/{task_id}/start",
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def start_research(task_id: UUID, input: ResearchStart) -> dict[str, Any]:
        if task_id in active_jobs:
            raise HTTPException(status_code=409, detail="任务当前阶段仍在运行")
        supplied_rules = _interactive_browser_rules(
            input.browser_session_grants,
            owner_authorized=input.owner_authorized,
        )
        try:
            with open_store() as store:
                context = store.get_task_context(task_id)
                if context["status"] not in {"review", "failed"}:
                    raise HTTPException(
                        status_code=409,
                        detail="任务必须处于等待范围确认状态才能开始研究",
                    )
                cards = store.load_json_artifacts(task_id, "research_scope_card")
                if not cards:
                    raise HTTPException(status_code=409, detail="范围卡尚未生成")
                scope_card = ResearchScopeCard.model_validate(cards[-1])
                try:
                    confirm_scope_card(
                        scope_card,
                        sensitivity=context["sensitivity"],
                        created_by=context["created_by"],
                        owner_authorized=input.owner_authorized,
                    )
                except ValueError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from error
                session_rules = supplied_rules
                owner_authorized = input.owner_authorized
                if not session_rules:
                    stored_grants = store.load_json_artifacts(
                        task_id,
                        "research_browser_session_grants",
                    )
                    if stored_grants:
                        session_rules = [
                            InteractiveBrowserRule.model_validate(item)
                            for item in stored_grants[-1].get("rules", [])
                        ]
                        owner_authorized = bool(
                            stored_grants[-1].get("owner_authorized")
                        )
                runner_kwargs: dict[str, Any] = {
                    "task_id": task_id,
                    "sensitivity": context["sensitivity"],
                    "created_by": context["created_by"],
                }
                if owner_authorized:
                    runner_kwargs["owner_authorized"] = True
                if session_rules:
                    runner_kwargs["interactive_browser_rules"] = session_rules
                projection = build_research_projection(store, task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error
        job = asyncio.create_task(
            runner(scope_card, **runner_kwargs),
            name=f"research-task-{task_id}",
        )
        active_jobs[task_id] = job
        job.add_done_callback(
            lambda finished, current_task_id=task_id: finish_job(
                current_task_id, "controller", finished
            )
        )
        return {"projection": projection, "accepted": True}

    @application.get("/api/v1/research/tasks/{task_id}/snapshot")
    def snapshot(task_id: UUID) -> dict[str, Any]:
        return {"projection": _projection(task_id)}

    @application.get("/api/v1/research/tasks/{task_id}/report")
    def report(task_id: UUID) -> dict[str, Any]:
        try:
            with open_store() as store:
                return {"report": build_report_projection(store, task_id)}
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error
        except LookupError as error:
            raise HTTPException(status_code=404, detail="研究报告尚未生成") from error

    @application.get("/api/v1/research/tasks/{task_id}/evidence")
    def evidence(task_id: UUID) -> dict[str, Any]:
        try:
            with open_store() as store:
                return {"evidence": build_evidence_library(store, task_id)}
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error
        except LookupError as error:
            raise HTTPException(status_code=404, detail="证据库尚未生成") from error

    @application.get("/api/v1/research/tasks/{task_id}/data")
    def task_data_catalog(task_id: UUID) -> dict[str, Any]:
        try:
            with open_store() as store:
                store.get_task_context(task_id)
                datasets = store.get_task_data_catalog(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error
        if not datasets:
            raise HTTPException(status_code=404, detail="任务数据库尚未生成")
        return {
            "task_id": str(task_id),
            "storage_model": "task_id isolated logical database",
            "datasets": datasets,
        }

    @application.get("/api/v1/research/tasks/{task_id}/data/{logical_name}")
    def task_dataset(
        task_id: UUID,
        logical_name: str,
        version: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        try:
            with open_store() as store:
                store.get_task_context(task_id)
                return {
                    "dataset": store.query_task_dataset_records(
                        task_id=task_id,
                        logical_name=logical_name,
                        version=version,
                        limit=max(1, min(limit, 500)),
                        offset=max(0, offset),
                    )
                }
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error
        except LookupError as error:
            raise HTTPException(status_code=404, detail="任务数据集不存在") from error

    @application.get("/api/v1/research/tasks/{task_id}/analysis")
    def task_analysis(task_id: UUID) -> dict[str, Any]:
        try:
            with open_store() as store:
                store.get_task_context(task_id)
                analysis = store.get_task_analysis(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error
        if not analysis["plans"]:
            raise HTTPException(status_code=404, detail="任务分析尚未运行")
        return {"task_id": str(task_id), "analysis": analysis}

    def latest_wiki(task_id: UUID) -> WikiSnapshot:
        with open_store() as store:
            try:
                store.get_task_context(task_id)
                values = store.load_json_artifacts(task_id, "task_knowledge_wiki")
            except KeyError as error:
                raise HTTPException(
                    status_code=404, detail="research task not found"
                ) from error
        if not values:
            raise HTTPException(
                status_code=404, detail="knowledge wiki is not available"
            )
        return WikiSnapshot.model_validate(values[-1])

    @application.get("/api/v1/research/tasks/{task_id}/wiki")
    def wiki(task_id: UUID) -> dict[str, Any]:
        value = latest_wiki(task_id)
        return {
            "wiki": {
                "task_id": str(value.task_id),
                "topic": value.topic,
                "generated_at": value.generated_at,
                "compiler_version": value.compiler_version,
                "pages": [
                    {
                        "slug": page.slug,
                        "title": page.title,
                        "page_type": page.page_type,
                        "summary": page.summary,
                        "fact_count": len(page.facts),
                        "links": page.links,
                    }
                    for page in value.pages
                ],
                "lint": value.lint,
                "retrieval_policy": value.retrieval_policy,
            }
        }

    @application.get("/api/v1/research/tasks/{task_id}/wiki/search")
    def wiki_search(task_id: UUID, q: str, limit: int = 8) -> dict[str, Any]:
        value = latest_wiki(task_id)
        hits = search_wiki(value, q, limit=max(1, min(limit, 20)))
        pages = follow_wiki_links(
            value,
            [str(hit["slug"]) for hit in hits[:3]],
            maximum_hops=2,
            maximum_pages=12,
        )
        return {
            "query": q,
            "hits": hits,
            "followed_page_slugs": [page.slug for page in pages],
            "sufficiency": assess_wiki_sufficiency(pages),
        }

    @application.get("/api/v1/research/tasks/{task_id}/wiki/pages/{slug}")
    def wiki_page(task_id: UUID, slug: str) -> dict[str, Any]:
        value = latest_wiki(task_id)
        page = next((item for item in value.pages if item.slug == slug), None)
        if page is None:
            raise HTTPException(status_code=404, detail="wiki page not found")
        return {"page": page.model_dump(mode="json")}

    @application.get("/api/v1/research/tasks/{task_id}/updates")
    def updates(task_id: UUID, limit: int = 100) -> dict[str, Any]:
        try:
            with open_store() as store:
                store.get_task_context(task_id)
                return {"updates": build_event_timeline(store, task_id, limit=max(1, min(limit, 200)))}
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error

    @application.get("/api/v1/research/tasks/{task_id}/report/markdown")
    def report_markdown(task_id: UUID) -> Response:
        try:
            with open_store() as store:
                store.get_task_context(task_id)
                with store.database.cursor() as cursor:
                    row = cursor.execute(
                        """
                        SELECT id FROM artifact
                        WHERE task_id = %s AND artifact_kind = 'final_research_report_markdown'
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (task_id,),
                    ).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Markdown 报告尚未生成")
                content = store.load_artifact_bytes(task_id, row[0])
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error
        return Response(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'inline; filename="research-report.md"'},
        )

    @application.get("/api/v1/research/tasks/{task_id}/events")
    async def events(task_id: UUID, request: Request) -> StreamingResponse:
        _projection(task_id)
        header_cursor = request.headers.get("last-event-id")
        try:
            initial_cursor = int(header_cursor) if header_cursor else None
        except ValueError:
            initial_cursor = None

        async def stream() -> Any:
            with open_store() as store:
                cursor = initial_cursor if initial_cursor is not None else latest_event_id(store, task_id)
            heartbeat = 0
            while not await request.is_disconnected():
                with open_store() as store:
                    new_events = events_after(store, task_id, cursor)
                if new_events:
                    cursor = int(new_events[-1]["id"])
                    projection = await asyncio.to_thread(_projection, task_id)
                    yield f"id: {cursor}\ndata: {json.dumps({'projection': projection}, ensure_ascii=False, default=str)}\n\n"
                    heartbeat = 0
                else:
                    heartbeat += 1
                    if heartbeat >= 15:
                        yield ": keep-alive\n\n"
                        heartbeat = 0
                await asyncio.sleep(1)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @application.patch("/api/v1/research/tasks/{task_id}/dimensions")
    def update_scope(task_id: UUID, input: DimensionScopeUpdate) -> dict[str, Any]:
        try:
            with open_store() as store:
                projection = build_research_projection(store, task_id)
                allowed = {item["id"] for item in projection["scope"]}
                selected = list(dict.fromkeys(input.selected_dimension_ids))
                if not allowed or not set(selected).issubset(allowed):
                    raise HTTPException(status_code=422, detail="研究维度包含未知标识")
                context = store.get_task_context(task_id)
                if context["status"] not in {"created", "review"}:
                    raise HTTPException(status_code=409, detail="当前研究状态不允许修改范围")
                store.save_json(
                    task_id=task_id,
                    artifact_kind="research_scope_selection",
                    filename="research-scope-selection.json",
                    value={"selected_dimension_ids": selected, "source": "frontend_api"},
                    sensitivity=context["sensitivity"],
                )
                store.append_event(
                    task_id,
                    "research.scope.updated",
                    "frontend-local",
                    {"selected_dimension_ids": selected},
                )
                return {"projection": build_research_projection(store, task_id)}
        except KeyError as error:
            raise HTTPException(status_code=404, detail="研究任务不存在") from error

    @application.post("/api/v1/research/tasks/{task_id}/commands")
    def command(task_id: UUID, input: ResearchCommand) -> dict[str, Any]:
        _projection(task_id)
        if input.command not in {"pause", "resume"}:
            raise HTTPException(status_code=422, detail="不支持的研究命令")
        raise HTTPException(
            status_code=409,
            detail="研究引擎尚未暴露协作式暂停点；为避免伪造状态，本命令暂不执行",
        )

    return application


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "trusted_researcher.api.app:app",
        host=os.environ.get("TR_API_HOST", "127.0.0.1"),
        port=int(os.environ.get("TR_API_PORT", "8000")),
        reload=False,
    )


if __name__ == "__main__":
    main()
