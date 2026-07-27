import { useEffect, useId, useRef, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  CheckCircle,
  Clock,
  FloppyDisk,
  SpinnerGap,
  Warning,
  X,
} from "@phosphor-icons/react";
import {
  fetchResearchScope,
  retryResearchScope,
  saveResearchScope,
  startResearchTask,
} from "../api/research.js";

const clone = (value) => JSON.parse(JSON.stringify(value));

function updateItem(setCard, collection, index, patch) {
  setCard((current) => {
    const next = clone(current);
    next[collection][index] = { ...next[collection][index], ...patch };
    return next;
  });
}

function ScopeSection({ eyebrow, title, children }) {
  return (
    <section className="scope-card-section">
      <header>
        <span>{eyebrow}</span>
        <h3>{title}</h3>
      </header>
      {children}
    </section>
  );
}

export function ScopeDialog({
  open,
  taskId,
  onClose,
  onStarted,
}) {
  const titleId = useId();
  const [card, setCard] = useState(null);
  const [revisionCount, setRevisionCount] = useState(0);
  const [state, setState] = useState("idle");
  const [error, setError] = useState("");
  const [retryGeneration, setRetryGeneration] = useState(0);
  const [loadedTaskId, setLoadedTaskId] = useState(null);
  const actionLockRef = useRef(false);

  useEffect(() => {
    if (!open || !taskId) return undefined;
    const controller = new AbortController();
    let timer;
    let disposed = false;
    setCard(null);
    setLoadedTaskId(null);
    setRevisionCount(0);
    setState("loading");
    setError("");

    const load = async () => {
      try {
        const result = await fetchResearchScope(taskId, { signal: controller.signal });
        if (disposed) return;
        if (result.scope_card) {
          setCard(clone(result.scope_card));
          setLoadedTaskId(taskId);
          setRevisionCount(result.revision_count || 0);
          setState("ready");
          setError("");
          return;
        }
        if (result.run_state === "failed" || result.run_state === "created") {
          setState("error");
          setError(
            result.failure?.error_message ||
              (result.run_state === "created"
                ? "任务未成功进入需求理解队列，可以立即重试。"
                : "需求理解失败，失败原因已记录在任务审计事件中。"),
          );
          return;
        }
        setState("preparing");
        timer = window.setTimeout(load, 1200);
      } catch (requestError) {
        if (disposed || requestError.name === "AbortError") return;
        setState("error");
        setError(requestError.message || "范围卡加载失败");
      }
    };

    void load();
    return () => {
      disposed = true;
      controller.abort();
      window.clearTimeout(timer);
      setCard(null);
      setLoadedTaskId(null);
      setRevisionCount(0);
      setState("idle");
      setError("");
      actionLockRef.current = false;
    };
  }, [open, retryGeneration, taskId]);

  useEffect(() => {
    if (!open) return undefined;
    const handleKeyDown = (event) => {
      if (event.key === "Escape" && state !== "saving" && state !== "starting") onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [onClose, open, state]);

  if (!open) return null;
  const visibleCard = loadedTaskId === taskId ? card : null;

  const save = async () => {
    if (!visibleCard || actionLockRef.current) return null;
    actionLockRef.current = true;
    setState("saving");
    setError("");
    try {
      const result = await saveResearchScope(taskId, visibleCard);
      setCard(clone(result.scope_card));
      setRevisionCount(result.revision_count || revisionCount + 1);
      setState("ready");
      return result.scope_card;
    } catch (requestError) {
      setState("error");
      setError(requestError.message || "范围卡保存失败");
      return null;
    } finally {
      actionLockRef.current = false;
    }
  };

  const retry = async () => {
    setState("loading");
    setError("");
    try {
      await retryResearchScope(taskId);
      setRetryGeneration((current) => current + 1);
    } catch (requestError) {
      setState("error");
      setError(requestError.message || "重新生成范围卡失败");
    }
  };

  const start = async () => {
    if (!visibleCard || actionLockRef.current) return;
    actionLockRef.current = true;
    setState("starting");
    setError("");
    try {
      const saved = await saveResearchScope(taskId, visibleCard);
      setRevisionCount(saved.revision_count || revisionCount + 1);
      await startResearchTask(taskId);
      setState("started");
      onStarted?.();
    } catch (requestError) {
      if (
        requestError.status === 409 &&
        String(requestError.message).includes("当前阶段仍在运行")
      ) {
        setState("started");
        onStarted?.();
        return;
      }
      setState("error");
      setError(requestError.message || "范围卡仍有未解决的关键歧义");
    } finally {
      actionLockRef.current = false;
    }
  };

  const busy = ["saving", "starting"].includes(state);
  const unresolvedEntities =
    card?.entities?.filter((item) => item.resolution_status === "unresolved").length || 0;
  const unresolvedAmbiguities =
    card?.ambiguities?.filter((item) => item.blocking && !item.selected_default).length || 0;
  const canStart = Boolean(
    visibleCard && !unresolvedEntities && !unresolvedAmbiguities && !busy,
  );

  return (
    <div className="scope-workspace-backdrop" role="presentation">
      <section
        className="scope-workspace"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
      >
        <header className="scope-workspace-header">
          <div className="scope-progress" aria-label="研究启动进度">
            <span className="is-done"><b>1</b>提出问题</span>
            <i />
            <span className="is-active"><b>2</b>确认范围</span>
            <i />
            <span><b>3</b>开始研究</span>
          </div>
          <button type="button" className="icon-button" onClick={onClose} disabled={busy} aria-label="关闭范围卡">
            <X size={20} />
          </button>
        </header>

        {!visibleCard ? (
          <div className="scope-loading" role="status">
            {state === "error" ? <Warning size={30} /> : <SpinnerGap className="spin" size={30} />}
            <h2>{state === "error" ? "范围卡暂时无法加载" : "正在理解问题并生成范围卡"}</h2>
            <p>
              {error ||
                "系统正在识别主体、时间范围、隐含假设、条件事件与需要确认的歧义。这里只准备研究，不会提前开始检索。"}
            </p>
            {state === "error" ? (
              <div className="scope-loading-actions">
                <button type="button" className="button-primary" onClick={retry}>重新生成范围卡</button>
                <button type="button" className="button-secondary" onClick={onClose}>返回任务</button>
              </div>
            ) : null}
          </div>
        ) : (
          <>
            <div className="scope-workspace-title">
              <div>
                <span>RESEARCH SCOPE CARD · REV {revisionCount}</span>
                <h2 id={titleId}>确认研究范围，再开始取证</h2>
                <p>所有默认值、修订和确认结果都会留在当前任务下，研究不会在你确认前启动。</p>
              </div>
              <div className={`scope-readiness ${canStart ? "is-ready" : ""}`}>
                {canStart ? <CheckCircle size={18} weight="fill" /> : <Warning size={18} weight="fill" />}
                {canStart ? "可开始研究" : `${unresolvedEntities + unresolvedAmbiguities} 项关键歧义待处理`}
              </div>
            </div>

            <div className="scope-workspace-body">
              <div className="scope-editor">
                <ScopeSection eyebrow="01 · QUESTION" title="问题与输出口径">
                  <label className="scope-field">
                    <span>原始问题（审计记录，不可修改）</span>
                    <textarea value={card.original_question} readOnly rows={3} />
                  </label>
                  <label className="scope-field">
                    <span>规范化研究问题</span>
                    <textarea
                      value={card.normalized_question}
                      onChange={(event) =>
                        setCard((current) => ({ ...current, normalized_question: event.target.value }))
                      }
                      rows={5}
                    />
                  </label>
                </ScopeSection>

                <ScopeSection eyebrow="02 · SUBJECTS" title="研究主体、别名与标识">
                  <div className="scope-stack">
                    {card.entities.map((entity, index) => (
                      <article className="scope-entity" key={`${entity.mention}-${index}`}>
                        <div className="scope-field-grid">
                          <label className="scope-field">
                            <span>用户提及</span>
                            <input value={entity.mention} readOnly />
                          </label>
                          <label className="scope-field">
                            <span>选定主体</span>
                            <input
                              value={entity.selected_name}
                              onChange={(event) =>
                                updateItem(setCard, "entities", index, {
                                  selected_name: event.target.value,
                                })
                              }
                            />
                          </label>
                          <label className="scope-field">
                            <span>解析状态</span>
                            <select
                              value={entity.resolution_status}
                              onChange={(event) =>
                                updateItem(setCard, "entities", index, {
                                  resolution_status: event.target.value,
                                })
                              }
                            >
                              <option value="user_explicit">用户已明确</option>
                              <option value="assumed_pending_verification">采用默认值，研究中核验</option>
                              <option value="unresolved">尚未解决</option>
                            </select>
                          </label>
                          <label className="scope-field">
                            <span>别名（逗号分隔）</span>
                            <input
                              value={(entity.aliases || []).join("，")}
                              onChange={(event) =>
                                updateItem(setCard, "entities", index, {
                                  aliases: event.target.value.split(/[，,]/).map((item) => item.trim()).filter(Boolean),
                                })
                              }
                            />
                          </label>
                        </div>
                        <p>{entity.rationale}</p>
                      </article>
                    ))}
                  </div>
                </ScopeSection>

                <ScopeSection eyebrow="03 · TIME" title="时间范围与情景边界">
                  <div className="scope-field-grid three">
                    <label className="scope-field">
                      <span>信息截止日</span>
                      <input
                        type="date"
                        value={card.time_scope.as_of}
                        onChange={(event) =>
                          setCard((current) => ({
                            ...current,
                            as_of: event.target.value,
                            time_scope: { ...current.time_scope, as_of: event.target.value },
                          }))
                        }
                      />
                    </label>
                    <label className="scope-field">
                      <span>回看起点</span>
                      <input
                        type="date"
                        value={card.time_scope.lookback_start || ""}
                        onChange={(event) =>
                          setCard((current) => ({
                            ...current,
                            time_scope: {
                              ...current.time_scope,
                              lookback_start: event.target.value || null,
                            },
                          }))
                        }
                      />
                    </label>
                    <label className="scope-field">
                      <span>预测期（月）</span>
                      <input
                        type="number"
                        min="1"
                        max="120"
                        value={card.time_scope.forecast_horizon_months || ""}
                        onChange={(event) =>
                          setCard((current) => ({
                            ...current,
                            time_scope: {
                              ...current.time_scope,
                              forecast_horizon_months: event.target.value
                                ? Number(event.target.value)
                                : null,
                            },
                          }))
                        }
                      />
                    </label>
                  </div>
                  <label className="scope-field">
                    <span>时间口径说明</span>
                    <textarea
                      rows={2}
                      value={card.time_scope.lookback_description}
                      onChange={(event) =>
                        setCard((current) => ({
                          ...current,
                          time_scope: {
                            ...current.time_scope,
                            lookback_description: event.target.value,
                          },
                        }))
                      }
                    />
                  </label>
                </ScopeSection>

                <ScopeSection eyebrow="04 · DIMENSIONS" title="研究维度与资料要求">
                  <div className="scope-stack">
                    {card.focus_areas.map((focus, index) => (
                      <article className="scope-focus" key={`${focus.label}-${index}`}>
                        <div className="scope-field-grid">
                          <label className="scope-field">
                            <span>维度</span>
                            <input
                              value={focus.label}
                              onChange={(event) =>
                                updateItem(setCard, "focus_areas", index, {
                                  label: event.target.value,
                                })
                              }
                            />
                          </label>
                          <label className="scope-field">
                            <span>优先级</span>
                            <select
                              value={focus.importance}
                              onChange={(event) =>
                                updateItem(setCard, "focus_areas", index, {
                                  importance: event.target.value,
                                })
                              }
                            >
                              <option value="critical">关键</option>
                              <option value="high">高</option>
                              <option value="medium">中</option>
                            </select>
                          </label>
                        </div>
                        <label className="scope-field">
                          <span>研究目标</span>
                          <textarea
                            rows={2}
                            value={focus.objective}
                            onChange={(event) =>
                              updateItem(setCard, "focus_areas", index, {
                                objective: event.target.value,
                              })
                            }
                          />
                        </label>
                        <div className="scope-chips">
                          {(focus.source_needs || []).map((source) => <span key={source}>{source}</span>)}
                        </div>
                      </article>
                    ))}
                  </div>
                </ScopeSection>
              </div>

              <aside className="scope-decisions">
                <div className="scope-decision-heading">
                  <span>DECISIONS</span>
                  <h3>歧义、默认值与假设</h3>
                  <p>阻塞项必须明确选择；可研究解决的项目会作为证据任务保留。</p>
                </div>

                {card.ambiguities.length ? card.ambiguities.map((ambiguity, index) => (
                  <article
                    className={`scope-decision ${ambiguity.blocking ? "is-blocking" : ""}`}
                    key={`${ambiguity.question}-${index}`}
                  >
                    <header>
                      <span>{ambiguity.blocking ? "需要你确认" : "已披露默认值"}</span>
                      <b>{ambiguity.materiality}</b>
                    </header>
                    <h4>{ambiguity.question}</h4>
                    <div className="scope-options">
                      {ambiguity.options.map((option) => (
                        <label key={option}>
                          <input
                            type="radio"
                            name={`ambiguity-${index}`}
                            checked={ambiguity.selected_default === option}
                            onChange={() =>
                              updateItem(setCard, "ambiguities", index, {
                                selected_default: option,
                              })
                            }
                          />
                          <span>{option}</span>
                        </label>
                      ))}
                    </div>
                    <p>{ambiguity.rationale}</p>
                  </article>
                )) : (
                  <div className="scope-empty-decision">
                    <CheckCircle size={22} />
                    未发现需要用户选择的关键歧义
                  </div>
                )}

                <div className="scope-assumptions">
                  <h4>待研究核验的假设</h4>
                  {card.assumptions.map((assumption, index) => (
                    <article key={`${assumption.statement}-${index}`}>
                      <span>{assumption.materiality}</span>
                      <p>{assumption.statement}</p>
                      <small>{assumption.basis}</small>
                    </article>
                  ))}
                </div>

                {card.conditioned_events.length ? (
                  <div className="scope-assumptions conditioned">
                    <h4>条件或未来事件</h4>
                    {card.conditioned_events.map((event) => (
                      <article key={event.mention}>
                        <span>{event.classification}</span>
                        <p>{event.mention}</p>
                        <small>{event.research_requirement}</small>
                      </article>
                    ))}
                  </div>
                ) : null}
              </aside>
            </div>

            {error ? <p className="scope-error" role="alert"><Warning size={17} />{error}</p> : null}

            <footer className="scope-workspace-footer">
              <button type="button" className="button-secondary" onClick={onClose} disabled={busy}>
                <ArrowLeft size={17} />返回修改问题
              </button>
              <div>
                <span><Clock size={15} />确认前不会开始检索</span>
                <button type="button" className="button-secondary" onClick={save} disabled={busy}>
                  {state === "saving" ? <SpinnerGap className="spin" size={17} /> : <FloppyDisk size={17} />}
                  保存修订
                </button>
                <button type="button" className="button-primary" onClick={start} disabled={!canStart}>
                  {state === "starting" ? <SpinnerGap className="spin" size={17} /> : <ArrowRight size={17} weight="bold" />}
                  确认范围并开始研究
                </button>
              </div>
            </footer>
          </>
        )}
      </section>
    </div>
  );
}
