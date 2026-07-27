const trimTrailingSlash = (value) => value.replace(/\/+$/, "");

const baseUrl = trimTrailingSlash((import.meta.env.VITE_RESEARCH_API_BASE_URL || "").trim());
const params = new URLSearchParams(window.location.search);
const configuredTaskId = params.get("taskId") || (import.meta.env.VITE_RESEARCH_TASK_ID || "").trim();

export const researchApiConfig = Object.freeze({
  baseUrl,
  taskId: configuredTaskId,
  available: Boolean(baseUrl),
  enabled: Boolean(baseUrl && configuredTaskId),
});

const statusLabels = {
  created: "等待开始",
  queued: "等待开始",
  intake: "正在解析研究范围",
  review: "等待范围确认",
  running: "正在交叉验证",
  paused: "研究已暂停",
  completed: "研究已完成",
  failed: "研究运行失败",
  archived: "研究已归档",
};

function normalizeCollection(value) {
  return Array.isArray(value) ? value : [];
}

function normalizeScope(scope) {
  return normalizeCollection(scope).map((item, index) =>
    typeof item === "string"
      ? { id: `scope-${index + 1}`, label: item, selected: true }
      : {
          id: item.id || item.dimension_id || `scope-${index + 1}`,
          label: item.label || item.name || item.title || `研究维度 ${index + 1}`,
          selected: item.selected !== false,
        },
  );
}

export function normalizeResearchSnapshot(payload, fallbackTaskId = "") {
  const root = payload?.projection || payload?.snapshot || payload || {};
  const task = root.task || {};
  const summary = root.summary || {};
  const runState = root.runState || root.run_state || task.status || root.status || "running";
  const capabilities = root.capabilities || {};

  return {
    taskId: root.taskId || root.task_id || task.id || fallbackTaskId,
    question: root.question || task.title || "未命名研究任务",
    runState,
    statusLabel:
      root.statusLabel || root.status_label || statusLabels[runState] || "正在处理研究任务",
    summary: {
      totalSources: Number(summary.totalSources ?? summary.total_sources ?? 0),
      independentSources: Number(
        summary.independentSources ?? summary.independent_sources ?? 0,
      ),
      asOf: summary.asOf || summary.as_of || task.as_of || "—",
    },
    sources: normalizeCollection(root.sources).map((source, index) => ({
      id: source.id || source.kind || `source-${index + 1}`,
      label: source.label || source.name || source.kind || `来源 ${index + 1}`,
      count: Number(source.count ?? 0),
      icon: source.icon || source.kind || "docs",
    })),
    outcomes: normalizeCollection(root.outcomes),
    activities: normalizeCollection(root.activities).map((activity, index) => ({
      id: activity.id || `activity-${index + 1}`,
      kind: activity.kind || activity.type || "progress",
      title: activity.title || "研究进度更新",
      time: activity.time || "—",
      body: activity.body || activity.message || "研究状态已更新。",
      source: activity.source || "来源：研究审计事件",
      tone: activity.tone || "blue",
    })),
    stages: normalizeCollection(root.stages),
    scope: normalizeScope(root.scope || root.scope_items || root.dimensions),
    scopeCard: {
      status: root.scope_card?.status || null,
      safeToProceed: Boolean(root.scope_card?.safe_to_proceed),
      confirmationReasons: normalizeCollection(root.scope_card?.confirmation_reasons),
      revisionCount: Number(root.scope_card?.revision_count ?? 0),
      confirmed: Boolean(root.scope_card?.confirmed),
    },
    heartbeat: {
      eventType: root.heartbeat?.event_type || null,
      updatedAt: root.heartbeat?.updated_at || null,
      activePhase: root.heartbeat?.active_phase || null,
    },
    capabilities: {
      canPause: Boolean(capabilities.canPause ?? capabilities.can_pause),
      canResume: Boolean(capabilities.canResume ?? capabilities.can_resume),
      canEditScope: Boolean(capabilities.canEditScope ?? capabilities.can_edit_scope),
      canStartResearch: Boolean(
        capabilities.canStartResearch ?? capabilities.can_start_research,
      ),
      hasScopeCard: Boolean(capabilities.hasScopeCard ?? capabilities.has_scope_card),
      scopeConfirmationRequired: Boolean(
        capabilities.scopeConfirmationRequired ??
          capabilities.scope_confirmation_required,
      ),
      hasReport: Boolean(capabilities.hasReport ?? capabilities.has_report),
      hasEvidence: Boolean(capabilities.hasEvidence ?? capabilities.has_evidence),
      hasUpdates: Boolean(capabilities.hasUpdates ?? capabilities.has_updates),
      hasTaskData: Boolean(capabilities.hasTaskData ?? capabilities.has_task_data),
      hasAnalysis: Boolean(capabilities.hasAnalysis ?? capabilities.has_analysis),
    },
  };
}

async function request(path, options = {}) {
  if (!baseUrl) throw new Error("研究 API 地址尚未配置");
  const response = await fetch(`${baseUrl}${path}`, {
    credentials: "include",
    ...options,
    headers: {
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    const problem = await response.json().catch(() => null);
    const error = new Error(
      problem?.message || problem?.detail || `研究服务返回 ${response.status}`,
    );
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

export async function createResearchTask(input, options = {}) {
  const payload = await request("/api/v1/research/tasks", {
    method: "POST",
    body: JSON.stringify(input),
    signal: options.signal,
  });
  return normalizeResearchSnapshot(payload);
}

export async function fetchResearchTasks(options = {}) {
  const payload = await request("/api/v1/research/tasks?limit=50", {
    signal: options.signal,
  });
  return normalizeCollection(payload?.tasks).map((task) => ({
    taskId: task.taskId || task.task_id,
    question: task.question || "未命名研究任务",
    runState: task.runState || task.run_state || "created",
    statusLabel:
      task.statusLabel ||
      task.status_label ||
      statusLabels[task.runState || task.run_state] ||
      task.runState ||
      task.run_state ||
      "等待开始",
    sensitivity: task.sensitivity || "public",
    asOf: task.asOf || task.as_of || "—",
    createdAt: task.createdAt || task.created_at,
    completedAt: task.completedAt || task.completed_at,
    taskKind: task.taskKind || task.task_kind || "research",
    hasScopeCard: Boolean(task.hasScopeCard ?? task.has_scope_card),
    hasReport: Boolean(task.hasReport ?? task.has_report),
    scopeConfirmationRequired: Boolean(
      task.scopeConfirmationRequired ?? task.scope_confirmation_required,
    ),
  }));
}

export async function fetchResearchSnapshot(taskId, options = {}) {
  const payload = await request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/snapshot`, {
    signal: options.signal,
  });
  return normalizeResearchSnapshot(payload, taskId);
}

export async function fetchResearchReport(taskId, options = {}) {
  const payload = await request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/report`, {
    signal: options.signal,
  });
  return payload.report;
}

export async function fetchEvidenceLibrary(taskId, options = {}) {
  const payload = await request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/evidence`, {
    signal: options.signal,
  });
  return payload.evidence;
}

export async function fetchResearchUpdates(taskId, options = {}) {
  const payload = await request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/updates?limit=200`, {
    signal: options.signal,
  });
  return payload.updates;
}

export async function fetchTaskDataCatalog(taskId, options = {}) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/data`, {
    signal: options.signal,
  });
}

export async function fetchTaskAnalysis(taskId, options = {}) {
  const payload = await request(
    `/api/v1/research/tasks/${encodeURIComponent(taskId)}/analysis`,
    { signal: options.signal },
  );
  return payload.analysis;
}

export async function fetchTaskWorkspace(taskId, options = {}) {
  const [catalog, analysis] = await Promise.all([
    fetchTaskDataCatalog(taskId, options),
    fetchTaskAnalysis(taskId, options).catch((error) => {
      if (error.status === 404) return { plans: [], runs: [] };
      throw error;
    }),
  ]);
  return { catalog, analysis };
}

export async function fetchTaskDatasetRecords(
  taskId,
  logicalName,
  { version, limit = 25, offset = 0, signal } = {},
) {
  const query = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  if (version) query.set("version", String(version));
  const payload = await request(
    `/api/v1/research/tasks/${encodeURIComponent(taskId)}/data/${encodeURIComponent(logicalName)}?${query}`,
    { signal },
  );
  return payload.dataset;
}

export function researchReportMarkdownUrl(taskId) {
  return `${baseUrl}/api/v1/research/tasks/${encodeURIComponent(taskId)}/report/markdown`;
}

export async function updateResearchScope(taskId, selectedDimensionIds) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/dimensions`, {
    method: "PATCH",
    body: JSON.stringify({ selected_dimension_ids: selectedDimensionIds }),
  });
}

export async function fetchResearchScope(taskId, options = {}) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/scope`, {
    signal: options.signal,
  });
}

export async function retryResearchScope(taskId, options = {}) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/scope/retry`, {
    method: "POST",
    signal: options.signal,
  });
}

export async function saveResearchScope(taskId, scopeCard, options = {}) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/scope`, {
    method: "PATCH",
    body: JSON.stringify({ scope_card: scopeCard }),
    signal: options.signal,
  });
}

export async function startResearchTask(taskId, input = {}, options = {}) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/start`, {
    method: "POST",
    body: JSON.stringify(input),
    signal: options.signal,
  });
}

export async function sendResearchCommand(taskId, command) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/commands`, {
    method: "POST",
    body: JSON.stringify({ command }),
  });
}

export function subscribeResearchEvents(taskId, handlers = {}) {
  if (!baseUrl) return () => {};
  const stream = new EventSource(
    `${baseUrl}/api/v1/research/tasks/${encodeURIComponent(taskId)}/events`,
    { withCredentials: true },
  );
  stream.onopen = () => handlers.onOpen?.();
  stream.onmessage = (message) => {
    try {
      handlers.onEvent?.(JSON.parse(message.data));
    } catch (error) {
      handlers.onError?.(error);
    }
  };
  stream.onerror = () => handlers.onError?.(new Error("研究事件流已断开"));
  return () => stream.close();
}
