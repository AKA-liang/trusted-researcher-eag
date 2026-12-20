# Frontend research API contract

This is the stable boundary between the React frontend and the Python research service.
The service builds this projection from `TaskStore`, controller reports, immutable artifacts,
and append-only task events; backend domain models are not exposed directly.

No real backend request is made unless both `VITE_RESEARCH_API_BASE_URL` and a task ID are
present. The task ID may come from `VITE_RESEARCH_TASK_ID` or `?taskId=<uuid>`.

## Create and switch tasks

- `GET /api/v1/research/tasks?limit=50` returns recent task metadata for the task switcher.
- `POST /api/v1/research/tasks` accepts:

```json
{
  "question": "研究问题",
  "as_of": "2026-07-23",
  "sensitivity": "public",
  "created_by": "frontend-local"
}
```

The API reserves the task ID, returns its initial projection, and schedules the real audited
research controller against that same task. The frontend then switches `?taskId=` and connects
to the task snapshot and SSE stream. A created task is never presented as a completed research
result.

Optional owner-authorized browser session fields:

```json
{
  "owner_authorized": true,
  "browser_session_grants": [
    {
      "domain": "example.com",
      "session_file": "example-session.json",
      "url_pattern": "^https://example\\.com/"
    }
  ]
}
```

A session grant is accepted only when owner authorization is true and the named Playwright
storage-state file exists inside `TR_BROWSER_SESSION_DIR`; arbitrary paths and missing or
invalid files return 422. The frontend must never upload cookie values in this request.

## Snapshot

`GET /api/v1/research/tasks/{task_id}/snapshot`

```json
{
  "task_id": "uuid",
  "question": "研究问题",
  "run_state": "queued|intake|review|running|paused|completed|failed",
  "status_label": "正在交叉验证",
  "summary": {
    "total_sources": 42,
    "independent_sources": 11,
    "as_of": "2026-07-21"
  },
  "sources": [
    { "id": "docs", "label": "官方文档", "count": 8, "icon": "docs" }
  ],
  "outcomes": [
    {
      "id": "facts",
      "label": "事实",
      "value": "27 条已验证",
      "description": "来自 9 个独立来源的可验证事实",
      "tone": "blue"
    }
  ],
  "activities": [
    {
      "id": "event-id",
      "title": "已验证的事实",
      "time": "10:42",
      "body": "事件摘要",
      "source": "来源：官方文档",
      "tone": "blue"
    }
  ],
  "stages": [
    { "id": "scope", "label": "范围确认", "state": "done|active|pending" }
  ],
  "scope": [
    { "id": "capabilities", "label": "核心能力与产品边界", "selected": true }
  ]
}
```

The response may alternatively wrap this object in `snapshot` or `projection`.

## Live events

`GET /api/v1/research/tasks/{task_id}/events` uses Server-Sent Events. Each `data:` record
may contain a complete `projection`/`snapshot`, or a lightweight event with `activity` and
`run_state`. EventSource reconnection is handled by the browser.

## Product views

- `GET /api/v1/research/tasks/{task_id}/report` returns the verified report, publication
  gate, Claim-to-Evidence expansion paths, contradictions, gaps, and methodology.
- `GET /api/v1/research/tasks/{task_id}/report/markdown` returns the latest immutable
  Markdown report artifact.
- `GET /api/v1/research/tasks/{task_id}/evidence` returns the final source registry with
  quality signals, linked Claim IDs, and public exact quotations.
- `GET /api/v1/research/tasks/{task_id}/updates?limit=200` returns the redacted append-only
  task audit timeline. The total count is independent of the requested page limit.
- `GET /api/v1/research/tasks/{task_id}/data` returns the task-local logical dataset
  catalog, including every immutable version, row count, schema, quality summary, data
  artifact, and content hash.
- `GET /api/v1/research/tasks/{task_id}/data/{logical_name}?version=2&limit=25&offset=0`
  returns one bounded page of records with provenance and quality metadata. Omitting
  `version` selects the latest dataset version.
- `GET /api/v1/research/tasks/{task_id}/analysis` returns versioned adaptive analysis
  plans and their per-method run ledger, including deterministic fallbacks, rejected
  methods, skipped prerequisites, quality checks, errors, and output artifact IDs.

## Commands

- `POST /api/v1/research/tasks/{task_id}/commands` with `{ "command": "pause|resume" }`.
- `PATCH /api/v1/research/tasks/{task_id}/scope` with
  `{ "selected_dimension_ids": ["capabilities"] }`.
- `POST /api/v1/research/tasks` creates and starts a real question-driven research task.

Command responses may return the same snapshot directly or wrap it in `projection`.
Until the controller implements cooperative pause/resume, the command endpoint rejects those
commands with HTTP 409 and the snapshot reports both capabilities as false. The frontend
disables the control and never pretends the state changed.

## Integration ownership

- Endpoint paths, transport, and normalization live only in `src/api/research.js`.
- Subscription and command state live only in `src/hooks/useResearchTask.js`.
- Visual components consume the normalized projection and do not import demo records.
- The backend implementation lives in `trusted_researcher.api`; it is intentionally a thin
  projection and transport layer over the existing research engine.
