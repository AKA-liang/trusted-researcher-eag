import { ArrowClockwise, CircleNotch } from "@phosphor-icons/react";

export function ResourceState({ resource, onRetry, children }) {
  if (resource.status === "ready") return children(resource.data);
  if (resource.status === "error") {
    return (
      <section className="resource-state resource-error" role="alert">
        <strong>内容加载失败</strong>
        <p>{resource.error?.message || "研究服务暂时不可用"}</p>
        <button type="button" className="button-secondary" onClick={onRetry}>
          <ArrowClockwise size={17} /> 重新加载
        </button>
      </section>
    );
  }
  return (
    <section className="resource-state" aria-live="polite">
      <CircleNotch size={28} className="spin" />
      <strong>正在读取任务产物</strong>
      <p>从不可变研究工件中构建可阅读视图…</p>
    </section>
  );
}
