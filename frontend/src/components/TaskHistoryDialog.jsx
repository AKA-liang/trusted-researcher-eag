import { useDeferredValue, useEffect, useMemo, useState } from "react";
import {
  ArrowRight,
  ClockCounterClockwise,
  Flask,
  MagnifyingGlass,
  Plus,
  X,
} from "@phosphor-icons/react";

const stateTone = {
  created: "queued",
  queued: "queued",
  intake: "running",
  running: "running",
  review: "review",
  completed: "completed",
  failed: "failed",
};

function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

export function TaskHistoryDialog({
  open,
  tasks = [],
  currentTaskId,
  loading = false,
  error = "",
  onClose,
  onSelect,
  onNew,
  onRetry,
}) {
  const [kind, setKind] = useState("research");
  const [query, setQuery] = useState("");
  const deferredQuery = useDeferredValue(query.trim().toLowerCase());

  useEffect(() => {
    if (!open) return undefined;
    const handleKeyDown = (event) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [onClose, open]);

  const counts = useMemo(
    () => ({
      all: tasks.length,
      research: tasks.filter((task) => task.taskKind !== "test").length,
      test: tasks.filter((task) => task.taskKind === "test").length,
    }),
    [tasks],
  );
  const visibleTasks = useMemo(
    () =>
      tasks.filter((task) => {
        const matchesKind =
          kind === "all" ||
          (kind === "test" ? task.taskKind === "test" : task.taskKind !== "test");
        const matchesQuery =
          !deferredQuery ||
          `${task.question} ${task.taskId} ${task.statusLabel}`.toLowerCase().includes(deferredQuery);
        return matchesKind && matchesQuery;
      }),
    [deferredQuery, kind, tasks],
  );

  if (!open) return null;

  return (
    <div className="dialog-backdrop task-history-backdrop" role="presentation" onMouseDown={onClose}>
      <section
        className="task-history-dialog task-center-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="task-history-title"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header>
          <div>
            <span>RESEARCH TASK CENTER</span>
            <h2 id="task-history-title">任务中心</h2>
          </div>
          <button type="button" onClick={onClose} aria-label="关闭"><X size={20} /></button>
        </header>

        <button className="task-history-new" type="button" onClick={onNew}>
          <span><Plus size={19} weight="bold" /></span>
          <div>
            <strong>研究一个新问题</strong>
            <small>先生成范围卡，确认后才开始正式研究</small>
          </div>
          <ArrowRight size={18} />
        </button>

        <div className="task-center-tools">
          <div className="task-kind-tabs" role="tablist" aria-label="任务类型">
            {[
              ["research", "正式研究"],
              ["test", "测试任务"],
              ["all", "全部"],
            ].map(([value, label]) => (
              <button
                type="button"
                role="tab"
                aria-selected={kind === value}
                className={kind === value ? "is-active" : ""}
                onClick={() => setKind(value)}
                key={value}
              >
                {value === "test" ? <Flask size={14} /> : null}
                {label}<span>{counts[value]}</span>
              </button>
            ))}
          </div>
          <label className="task-search">
            <MagnifyingGlass size={16} />
            <input
              type="search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="搜索问题或任务 ID"
            />
          </label>
        </div>

        <div className="task-history-list" aria-live="polite">
          {loading ? <div className="task-history-state">正在读取研究任务…</div> : null}
          {!loading && error ? (
            <div className="task-history-state is-error">
              <span>{error}</span>
              <button type="button" onClick={onRetry}>重新加载</button>
            </div>
          ) : null}
          {!loading && !error && visibleTasks.length === 0 ? (
            <div className="task-history-state">
              <ClockCounterClockwise size={22} />
              当前筛选下没有任务
            </div>
          ) : null}
          {!loading && !error
            ? visibleTasks.map((task) => {
                const active = task.taskId === currentTaskId;
                return (
                  <button
                    className={`task-history-row ${active ? "is-current" : ""}`}
                    type="button"
                    onClick={() => onSelect(task)}
                    key={task.taskId}
                    aria-current={active ? "true" : undefined}
                  >
                    <span className={`task-state-dot is-${stateTone[task.runState] || "queued"}`} />
                    <span className="task-history-copy">
                      <strong>{task.question}</strong>
                      <small>
                        {task.statusLabel} · 截至 {task.asOf} · {formatDate(task.createdAt)}
                      </small>
                    </span>
                    {task.taskKind === "test" ? <em className="task-kind-badge">测试</em> : null}
                    {active ? <em>当前</em> : <ArrowRight size={16} />}
                  </button>
                );
              })
            : null}
        </div>
      </section>
    </div>
  );
}
