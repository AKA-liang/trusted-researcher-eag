import { Check, Circle } from "@phosphor-icons/react";

export function StageRail({ stages = [], onStageSelect }) {
  const lastReachedIndex = stages.reduce(
    (latest, stage, index) => (stage.state === "done" || stage.state === "active" ? index : latest),
    0,
  );
  const progress = stages.length > 1 ? (lastReachedIndex / (stages.length - 1)) * 100 : 0;

  return (
    <nav className="stage-rail" aria-label="研究阶段">
      <div className="stage-progress" aria-hidden="true"><span style={{ width: `${progress}%` }} /></div>
      {stages.map((stage) => (
        <button
          className={`stage-step stage-${stage.state}`}
          key={stage.id}
          type="button"
          onClick={() => onStageSelect(stage)}
          aria-current={stage.state === "active" ? "step" : undefined}
        >
          <span className="stage-node">
            {stage.state === "done" ? <Check size={15} weight="bold" /> : <Circle size={10} weight="fill" />}
          </span>
          <strong>{stage.label}</strong>
          <small>{stage.state === "done" ? "已完成" : stage.state === "active" ? "进行中" : "等待中"}</small>
        </button>
      ))}
    </nav>
  );
}
