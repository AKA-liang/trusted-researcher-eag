import { useCallback, useEffect, useRef, useState } from "react";
import { gsap } from "gsap";
import {
  BookOpenText,
  CaretDown,
  ClockCounterClockwise,
  Eye,
  Pause,
  Play,
  Plus,
  Pulse,
  Question,
} from "@phosphor-icons/react";
import prismLogo from "./assets/prism-logo.png";
import {
  createResearchTask,
  fetchResearchTasks,
  researchApiConfig,
  researchReportMarkdownUrl,
} from "./api/research.js";
import { ActivityPanel } from "./components/ActivityPanel.jsx";
import { EvidenceLibrary } from "./components/EvidenceLibrary.jsx";
import { NewResearchDialog } from "./components/NewResearchDialog.jsx";
import { ResilientImage } from "./components/ResilientImage.jsx";
import { ReportViewer } from "./components/ReportViewer.jsx";
import { ResourceState } from "./components/ResourceState.jsx";
import { ScopeDialog } from "./components/ScopeDialog.jsx";
import { SignalStage } from "./components/SignalStage.jsx";
import { StageRail } from "./components/StageRail.jsx";
import { TaskHistoryDialog } from "./components/TaskHistoryDialog.jsx";
import { TaskDataWorkspace } from "./components/TaskDataWorkspace.jsx";
import { UpdateTracker } from "./components/UpdateTracker.jsx";
import { useResearchResources } from "./hooks/useResearchResources.js";
import { useResearchTask } from "./hooks/useResearchTask.js";

const navItems = [
  { id: "research", label: "研究任务", capability: null },
  { id: "evidence", label: "证据库", capability: "hasEvidence" },
  { id: "updates", label: "更新追踪", capability: "hasUpdates" },
  { id: "workspace", label: "任务数据", capability: "hasTaskData" },
];
const validViews = new Set(["research", "evidence", "updates", "workspace", "report"]);

function initialView() {
  const requested = new URLSearchParams(window.location.search).get("view");
  return validViews.has(requested) ? requested : "research";
}

function DetailContent({ activeView, resource, loadResource, taskId, onBack }) {
  return (
    <ResourceState
      resource={resource}
      onRetry={() => void loadResource(activeView).catch(() => undefined)}
    >
      {(data) => {
        if (activeView === "evidence") return <EvidenceLibrary evidence={data} />;
        if (activeView === "updates") return <UpdateTracker updates={data} />;
        if (activeView === "workspace") {
          return <TaskDataWorkspace workspace={data} taskId={taskId} />;
        }
        return (
          <ReportViewer
            report={data}
            markdownUrl={researchReportMarkdownUrl(taskId)}
            onBack={onBack}
          />
        );
      }}
    </ResourceState>
  );
}

export function App() {
  const appRef = useRef(null);
  const [taskId, setTaskId] = useState(researchApiConfig.taskId);
  const [scopeOpen, setScopeOpen] = useState(false);
  const [newResearchOpen, setNewResearchOpen] = useState(false);
  const [taskHistoryOpen, setTaskHistoryOpen] = useState(false);
  const [taskCreatePending, setTaskCreatePending] = useState(false);
  const [recentTasks, setRecentTasks] = useState([]);
  const [tasksLoading, setTasksLoading] = useState(false);
  const [tasksError, setTasksError] = useState("");
  const [activeView, setActiveView] = useState(initialView);
  const [toast, setToast] = useState("");
  const {
    snapshot,
    isLive,
    connectionState,
    error,
    commandPending,
    togglePaused,
    confirmScope,
  } = useResearchTask(taskId);
  const { getResource, loadResource } = useResearchResources({
    isLive,
    taskId: taskId || snapshot.taskId,
  });
  const paused = snapshot.runState === "paused";
  const isOverview = activeView === "research";
  const activeNav = activeView === "report" ? "research" : activeView;
  const canTogglePause = paused
    ? snapshot.capabilities?.canResume
    : snapshot.capabilities?.canPause;
  const hasReport = snapshot.capabilities?.hasReport;
  const activeStage =
    snapshot.stages.find((stage) => stage.state === "active") ||
    snapshot.stages.find((stage) => stage.state === "pending") ||
    snapshot.stages.at(-1);
  const heartbeatTime = snapshot.heartbeat?.updatedAt
    ? new Date(snapshot.heartbeat.updatedAt).toLocaleTimeString("zh-CN", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      })
    : "等待首个事件";

  const loadTasks = useCallback(async () => {
    if (!researchApiConfig.available) return;
    setTasksLoading(true);
    setTasksError("");
    try {
      setRecentTasks(await fetchResearchTasks());
    } catch (tasksRequestError) {
      setTasksError(tasksRequestError.message || "研究任务加载失败");
    } finally {
      setTasksLoading(false);
    }
  }, []);

  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const context = gsap.context(() => {
      const summaryElements = appRef.current?.querySelectorAll(".task-summary > *") || [];
      const detailElements = appRef.current?.querySelectorAll(
        ".source-lane, .outcome, .activity-item",
      ) || [];
      if (summaryElements.length) {
        gsap.from(summaryElements, {
          opacity: 0,
          y: 12,
          duration: 0.72,
          stagger: 0.08,
          ease: "power3.out",
        });
      }
      if (detailElements.length) {
        gsap.from(detailElements, {
          opacity: 0,
          x: -10,
          duration: 0.68,
          stagger: 0.05,
          delay: 0.2,
          ease: "power2.out",
        });
      }
    }, appRef);
    return () => context.revert();
  }, []);

  useEffect(() => {
    if (!toast) return undefined;
    const timer = window.setTimeout(() => setToast(""), 2600);
    return () => window.clearTimeout(timer);
  }, [toast]);

  useEffect(() => {
    if (error) setToast(error.message || "研究服务暂时不可用");
  }, [error]);

  useEffect(() => {
    const url = new URL(window.location.href);
    if (activeView === "research") url.searchParams.delete("view");
    else url.searchParams.set("view", activeView);
    window.history.replaceState(null, "", url);
    if (activeView !== "research") {
      void loadResource(activeView).catch(() => undefined);
    }
  }, [activeView, loadResource]);

  useEffect(() => {
    if (snapshot.capabilities?.scopeConfirmationRequired) setScopeOpen(true);
  }, [snapshot.capabilities?.scopeConfirmationRequired]);

  const showToast = (message) => setToast(message);

  const selectTask = (nextTaskId) => {
    if (!nextTaskId || nextTaskId === taskId) {
      setTaskHistoryOpen(false);
      return;
    }
    const url = new URL(window.location.href);
    url.searchParams.set("taskId", nextTaskId);
    url.searchParams.delete("view");
    window.history.pushState(null, "", url);
    setTaskId(nextTaskId);
    setActiveView("research");
    setScopeOpen(false);
    setTaskHistoryOpen(false);
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  const openTaskHistory = () => {
    setTaskHistoryOpen(true);
    void loadTasks();
  };

  const handleCreateResearch = async (input) => {
    setTaskCreatePending(true);
    try {
      const created = await createResearchTask(input);
      if (!created.taskId) throw new Error("研究服务没有返回任务标识");
      const url = new URL(window.location.href);
      url.searchParams.set("taskId", created.taskId);
      url.searchParams.delete("view");
      window.history.pushState(null, "", url);
      setTaskId(created.taskId);
      setActiveView("research");
      setNewResearchOpen(false);
      setScopeOpen(true);
      showToast("研究任务已创建，正在解析问题与研究范围");
      void loadTasks();
    } finally {
      setTaskCreatePending(false);
    }
  };

  const openView = (view) => {
    setActiveView(view);
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  const preloadView = (view) => {
    if (view !== "research") void loadResource(view).catch(() => undefined);
  };

  const handlePause = async () => {
    try {
      const nextPaused = await togglePaused();
      showToast(nextPaused ? "研究已暂停" : "研究已继续");
    } catch (commandError) {
      showToast(commandError.message || "研究状态更新失败");
    }
  };

  const handleStageSelect = (stage) => {
    if (stage.id === "report" && stage.state === "done" && hasReport) {
      openView("report");
      return;
    }
    if (stage.id === "scope") {
      setScopeOpen(true);
      return;
    }
    showToast(`${stage.label}：${stage.state === "done" ? "已完成" : stage.state === "active" ? "正在进行" : "等待前序阶段完成"}`);
  };

  return (
    <div className="app-shell" ref={appRef}>
      <header className="app-header">
        <a className="brand" href="#top" aria-label="可信研究员首页" onClick={() => openView("research")}>
          <ResilientImage
            src={prismLogo}
            alt=""
            className="brand-logo"
            fallback={<span className="brand-logo-fallback">TR</span>}
          />
          <span>可信研究员</span>
        </a>
        <nav className="main-nav" aria-label="主导航">
          {navItems.map((item) => {
            const available = !item.capability || snapshot.capabilities?.[item.capability];
            return (
              <button
                type="button"
                key={item.id}
                className={activeNav === item.id ? "is-active" : ""}
                onClick={() => openView(item.id)}
                onPointerEnter={() => available && preloadView(item.id)}
                onFocus={() => available && preloadView(item.id)}
                disabled={!available && isLive}
                aria-current={activeNav === item.id ? "page" : undefined}
              >
                {item.label}
              </button>
            );
          })}
        </nav>
        <div className="profile-tools">
          <button
            className="header-task-history"
            type="button"
            onClick={openTaskHistory}
          >
            <ClockCounterClockwise size={17} />
            任务列表
          </button>
          <button
            className="header-new-research"
            type="button"
            onClick={() => setNewResearchOpen(true)}
          >
            <Plus size={17} weight="bold" />
            新建研究
          </button>
          <button type="button" aria-label="帮助" onClick={() => showToast("报告中的每条结论都可展开到证据原文") }>
            <Question size={19} />
          </button>
          <span className="divider" />
          <span className="avatar">TR</span>
          <button className="profile-menu" type="button" onClick={() => showToast("当前身份：研究员") }>
            研究员 <CaretDown size={14} />
          </button>
        </div>
      </header>

      <main className={`research-layout ${isOverview ? "" : "is-detail-view"}`} id="top">
        <section className={`workbench ${isOverview ? "" : "workbench-detail"}`}>
          <header className="task-summary">
            <div className="task-copy">
              <button className="task-label task-context-trigger" type="button" onClick={openTaskHistory}>
                当前研究任务 <CaretDown size={13} />
              </button>
              <h1>{snapshot.question}</h1>
              <div className="task-meta">
                <span className={`live-dot ${paused ? "is-paused" : ""}`} />
                <span>{snapshot.statusLabel}</span>
                <b>·</b><span>{snapshot.summary.totalSources} 个来源</span>
                <b>·</b><span>{snapshot.summary.independentSources} 个独立来源</span>
                <b>·</b><span>{snapshot.summary.asOf}</span>
              </div>
            </div>
            <div className="task-actions">
              {hasReport ? (
                <button
                  className="button-primary"
                  type="button"
                  onClick={() => openView("report")}
                  onPointerEnter={() => preloadView("report")}
                  onFocus={() => preloadView("report")}
                >
                  <BookOpenText size={18} weight="bold" /> 查看研究报告
                </button>
              ) : null}
              <button
                className={hasReport ? "button-secondary" : "button-primary"}
                type="button"
                onClick={() => setScopeOpen(true)}
                disabled={!snapshot.scope.length}
                title={snapshot.scope.length ? undefined : "研究范围正在生成"}
              >
                <Eye size={17} weight="bold" />
                {snapshot.scope.length ? "审阅研究范围" : "正在生成研究范围"}
              </button>
              {canTogglePause ? (
                <button className="button-secondary" type="button" onClick={handlePause} disabled={commandPending}>
                  {paused ? <Play size={17} weight="fill" /> : <Pause size={17} weight="fill" />}
                  {paused ? "继续研究" : "暂停研究"}
                </button>
              ) : null}
            </div>
          </header>

          {isOverview ? (
            <>
              <div className="research-stage-stack">
                <div className="plan-heartbeat" role="status" aria-live="polite">
                  <span className="plan-heartbeat-icon"><Pulse size={17} weight="bold" /></span>
                  <div>
                    <strong>计划心跳 · {activeStage?.label || "准备研究"}</strong>
                    <small>
                      {snapshot.heartbeat?.eventType || "等待研究事件"} · 最近更新 {heartbeatTime}
                    </small>
                  </div>
                  <span>
                    范围卡 REV {snapshot.scopeCard?.revisionCount || 0}
                    {snapshot.scopeCard?.confirmed ? " · 已确认" : ""}
                  </span>
                </div>
                <SignalStage
                  paused={paused}
                  question={snapshot.question}
                  sources={snapshot.sources}
                  outcomes={snapshot.outcomes}
                  onSourceSelect={(source) => showToast(source ? `已聚焦：${source.label} · ${source.count} 个来源` : "已恢复全部来源")}
                />
              </div>
              <StageRail stages={snapshot.stages} onStageSelect={handleStageSelect} />
            </>
          ) : (
            <DetailContent
              activeView={activeView}
              resource={getResource(activeView)}
              loadResource={loadResource}
              taskId={taskId || snapshot.taskId}
              onBack={() => openView("research")}
            />
          )}
        </section>
        {isOverview ? (
          <ActivityPanel
            paused={paused}
            activities={snapshot.activities}
            connectionState={connectionState}
            isLive={isLive}
          />
        ) : null}
      </main>

      <NewResearchDialog
        open={newResearchOpen}
        busy={taskCreatePending}
        onClose={() => setNewResearchOpen(false)}
        onCreate={handleCreateResearch}
      />
      <TaskHistoryDialog
        open={taskHistoryOpen}
        tasks={recentTasks}
        currentTaskId={taskId}
        loading={tasksLoading}
        error={tasksError}
        onClose={() => setTaskHistoryOpen(false)}
        onRetry={() => void loadTasks()}
        onSelect={(task) => selectTask(task.taskId)}
        onNew={() => {
          setTaskHistoryOpen(false);
          setNewResearchOpen(true);
        }}
      />
      <ScopeDialog
        key={taskId || snapshot.taskId || "scope-dialog"}
        open={scopeOpen}
        taskId={taskId || snapshot.taskId}
        items={snapshot.scope}
        busy={commandPending}
        onClose={() => setScopeOpen(false)}
        onStarted={() => {
          setScopeOpen(false);
          showToast("范围已确认，正式研究开始运行");
        }}
        onConfirm={async (selectedIds) => {
          try {
            await confirmScope(selectedIds);
            setScopeOpen(false);
            showToast(`研究范围已更新 · ${selectedIds.length} 个维度`);
          } catch (scopeError) {
            showToast(scopeError.message || "研究范围更新失败");
          }
        }}
      />
      <div className={`toast ${toast ? "is-visible" : ""}`} role="status" aria-live="polite">{toast}</div>
    </div>
  );
}
