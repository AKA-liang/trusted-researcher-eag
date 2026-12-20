import { useMemo, useState } from "react";
import { CheckCircle, Pulse, Question, Warning } from "@phosphor-icons/react";

const filters = [
  { id: "all", label: "全部" },
  { id: "verified", label: "已验证" },
  { id: "conflict", label: "反证" },
  { id: "unknown", label: "异常" },
  { id: "progress", label: "过程" },
];

const icons = { verified: CheckCircle, conflict: Warning, unknown: Question, progress: Pulse };

function formatDate(value) {
  if (!value) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(value));
}

export function UpdateTracker({ updates }) {
  const [filter, setFilter] = useState("all");
  const visibleEvents = useMemo(
    () => updates.events.filter((event) => filter === "all" || event.kind === filter),
    [filter, updates.events],
  );

  return (
    <section className="detail-surface update-tracker" aria-labelledby="updates-title">
      <header className="detail-heading">
        <div>
          <span>Audit Timeline</span>
          <h2 id="updates-title">更新追踪</h2>
          <p>来自后端追加式审计日志；研究失败、重试和降级不会被隐藏。</p>
        </div>
        <div className="detail-metrics">
          <span><strong>{updates.total}</strong> 条审计事件</span>
          <span><strong>{updates.events.length}</strong> 条最近记录</span>
        </div>
      </header>
      <nav className="timeline-filters" aria-label="事件筛选">
        {filters.map((item) => (
          <button
            type="button"
            className={filter === item.id ? "is-active" : ""}
            onClick={() => setFilter(item.id)}
            key={item.id}
          >
            {item.label}
          </button>
        ))}
      </nav>
      <div className="timeline-list">
        {visibleEvents.map((event) => {
          const Icon = icons[event.kind] || Pulse;
          return (
            <article className={`timeline-event event-${event.tone}`} key={event.event_id}>
              <span className="timeline-icon"><Icon size={18} weight="bold" /></span>
              <div>
                <header>
                  <strong>{event.title}</strong>
                  <time>{formatDate(event.created_at)}</time>
                </header>
                <p>{event.body}</p>
                <div className="event-meta">
                  <code>{event.event_type}</code>
                  <span>执行者：{event.actor}</span>
                </div>
                {Object.keys(event.details || {}).length ? (
                  <details className="event-details">
                    <summary>查看结构化记录</summary>
                    <pre>{JSON.stringify(event.details, null, 2)}</pre>
                  </details>
                ) : null}
              </div>
            </article>
          );
        })}
      </div>
      {!visibleEvents.length ? <div className="empty-state">当前类别没有审计事件。</div> : null}
    </section>
  );
}
