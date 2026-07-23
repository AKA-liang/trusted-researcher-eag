const trimTrailingSlash = (value) => value.replace(/\/+$/, "");

const baseUrl = trimTrailingSlash((import.meta.env.VITE_RESEARCH_API_BASE_URL || "").trim());
const params = new URLSearchParams(window.location.search);
const configuredTaskId = params.get("taskId") || (import.meta.env.VITE_RESEARCH_TASK_ID || "").trim();

export const researchApiConfig = Object.freeze({
  baseUrl,
  taskId: configuredTaskId,
  enabled: Boolean(baseUrl && configuredTaskId),
});

const statusLabels = {
  queued: "等待开始",
  intake: "正在解析研究范围",
  review: "等待范围确认",
  running: "正在交叉验证",
  paused: "研究已暂停",
  completed: "研究已完成",
  failed: "研究运行失败",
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
    activities: normalizeCollection(root.activities),
    stages: normalizeCollection(root.stages),
    scope: normalizeScope(root.scope || root.scope_items || root.dimensions),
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
    throw new Error(problem?.message || problem?.detail || `研究服务返回 ${response.status}`);
  }
  return response.status === 204 ? null : response.json();
}

export async function createResearchTask(input, options = {}) {
  return request("/api/v1/research/tasks", {
    method: "POST",
    body: JSON.stringify(input),
    signal: options.signal,
  });
}

export async function fetchResearchSnapshot(taskId, options = {}) {
  const payload = await request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/snapshot`, {
    signal: options.signal,
  });
  return normalizeResearchSnapshot(payload, taskId);
}

export async function updateResearchScope(taskId, selectedDimensionIds) {
  return request(`/api/v1/research/tasks/${encodeURIComponent(taskId)}/scope`, {
    method: "PATCH",
    body: JSON.stringify({ selected_dimension_ids: selectedDimensionIds }),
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
