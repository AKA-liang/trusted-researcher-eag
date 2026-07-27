import { CheckCircle, Pulse, Question, Warning } from "@phosphor-icons/react";

const icons = {
  verified: CheckCircle,
  conflict: Warning,
  unknown: Question,
};

const connectionLabels = {
  connecting: "正在连接",
  reconnecting: "正在重连",
  error: "连接失败",
};

export function ActivityPanel({ paused, activities = [], connectionState, isLive }) {
  const liveLabel = paused
    ? "已暂停"
    : isLive
      ? connectionLabels[connectionState] || "实时更新"
      : "实时更新";

  return (
    <aside className="activity-panel" aria-label="实时动态">
      <header>
        <h2>实时动态</h2>
        <span className={paused ? "is-paused" : ""}>
          <i /> {liveLabel}
        </span>
      </header>
      <div className="activity-list">
        {activities.map((activity, index) => {
          const Icon = icons[activity.kind || activity.id] || Pulse;
          return (
            <article
              className={`activity-item activity-${activity.tone}`}
              key={activity.id}
              style={{ "--delay": `${index * 0.16}s` }}
            >
              <div className="activity-heading">
                <span className="activity-icon"><Icon size={17} weight="bold" /></span>
                <strong>{activity.title}</strong>
                <time>{activity.time}</time>
              </div>
              <p>{activity.body}</p>
              <small>{activity.source}</small>
            </article>
          );
        })}
      </div>
      <footer><Pulse size={16} /> 研究过程中将持续更新证据</footer>
    </aside>
  );
}
