# Frontend research API contract

This is a frontend-owned boundary while the Python research controller is evolving. The
current frontend does not require backend domain models to be exposed directly. The server
may build this projection from `TaskStore`, controller reports, artifacts, and task events.

No real backend request is made unless both `VITE_RESEARCH_API_BASE_URL` and a task ID are
present. The task ID may come from `VITE_RESEARCH_TASK_ID` or `?taskId=<uuid>`.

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

## Commands

- `POST /api/v1/research/tasks/{task_id}/commands` with `{ "command": "pause|resume" }`.
- `PATCH /api/v1/research/tasks/{task_id}/scope` with
  `{ "selected_dimension_ids": ["capabilities"] }`.
- `POST /api/v1/research/tasks` is reserved for the task-creation screen and accepts the
  backend-approved intake payload.

Command responses may return the same snapshot directly or wrap it in `projection`.
Until the controller implements cooperative pause/resume, the command endpoint may reject
those commands with a clear problem response; the frontend will show that message and will
not pretend the state changed.

## Integration ownership

- Endpoint paths, transport, and normalization live only in `src/api/research.js`.
- Subscription and command state live only in `src/hooks/useResearchTask.js`.
- Visual components consume the normalized projection and do not import demo records.
- The Python backend is intentionally untouched by this frontend integration pass.
