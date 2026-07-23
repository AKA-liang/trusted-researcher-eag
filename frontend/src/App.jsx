import { useEffect, useRef, useState } from "react";
import { gsap } from "gsap";
import {
  CaretDown,
  Eye,
  Pause,
  Play,
  Question,
} from "@phosphor-icons/react";
import prismLogo from "./assets/prism-logo.png";
import { ActivityPanel } from "./components/ActivityPanel.jsx";
import { ScopeDialog } from "./components/ScopeDialog.jsx";
import { SignalStage } from "./components/SignalStage.jsx";
import { StageRail } from "./components/StageRail.jsx";
import { useResearchTask } from "./hooks/useResearchTask.js";

const navItems = ["研究任务", "证据库", "更新追踪"];

export function App() {
  const appRef = useRef(null);
  const [scopeOpen, setScopeOpen] = useState(false);
  const [activeNav, setActiveNav] = useState("研究任务");
  const [toast, setToast] = useState("");
  const {
    snapshot,
    isLive,
    connectionState,
    error,
    commandPending,
    togglePaused,
    confirmScope,
  } = useResearchTask();
  const paused = snapshot.runState === "paused";

  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const context = gsap.context(() => {
      gsap.from(".task-summary > *", {
        opacity: 0,
        y: 12,
        duration: 0.72,
        stagger: 0.08,
        ease: "power3.out",
      });
      gsap.from(".source-lane, .outcome, .activity-item", {
        opacity: 0,
        x: -10,
        duration: 0.68,
        stagger: 0.05,
        delay: 0.2,
        ease: "power2.out",
      });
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

  const showToast = (message) => setToast(message);

  const handleNav = (item) => {
    setActiveNav(item);
    if (item !== "研究任务") showToast(`${item}视图已切换`);
  };

  const handlePause = async () => {
    try {
      const nextPaused = await togglePaused();
      showToast(nextPaused ? "研究已暂停" : "研究已继续");
    } catch (commandError) {
      showToast(commandError.message || "研究状态更新失败");
    }
  };

  return (
    <div className="app-shell" ref={appRef}>
      <header className="app-header">
        <a className="brand" href="#top" aria-label="可信研究员首页">
          <img src={prismLogo} alt="" />
          <span>可信研究员</span>
        </a>
        <nav className="main-nav" aria-label="主导航">
          {navItems.map((item) => (
            <button
              type="button"
              key={item}
              className={activeNav === item ? "is-active" : ""}
              onClick={() => handleNav(item)}
            >
              {item}
            </button>
          ))}
        </nav>
        <div className="profile-tools">
          <button type="button" aria-label="帮助" onClick={() => showToast("研究中的每条结论都可展开证据链") }>
            <Question size={19} />
          </button>
          <span className="divider" />
          <span className="avatar">TR</span>
          <button className="profile-menu" type="button" onClick={() => showToast("当前身份：研究员") }>
            研究员 <CaretDown size={14} />
          </button>
        </div>
      </header>

      <main className="research-layout" id="top">
        <section className="workbench">
          <header className="task-summary">
            <div className="task-copy">
              <span className="task-label">当前研究任务 <i>✦</i></span>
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
              <button className="button-primary" type="button" onClick={() => setScopeOpen(true)}>
                <Eye size={17} weight="bold" /> 审阅研究范围
              </button>
              <button className="button-secondary" type="button" onClick={handlePause} disabled={commandPending}>
                {paused ? <Play size={17} weight="fill" /> : <Pause size={17} weight="fill" />}
                {paused ? "继续研究" : "暂停研究"}
              </button>
            </div>
          </header>

          <SignalStage
            paused={paused}
            question={snapshot.question}
            sources={snapshot.sources}
            outcomes={snapshot.outcomes}
            onSourceSelect={(source) => showToast(source ? `已聚焦：${source.label} · ${source.count} 个来源` : "已恢复全部来源")}
          />
          <StageRail stages={snapshot.stages} onStageSelect={(stage) => showToast(`${stage.label}：${stage.state === "done" ? "已完成" : stage.state === "active" ? "正在进行" : "等待前序阶段完成"}`)} />
        </section>
        <ActivityPanel
          paused={paused}
          activities={snapshot.activities}
          connectionState={connectionState}
          isLive={isLive}
        />
      </main>

      <ScopeDialog
        open={scopeOpen}
        items={snapshot.scope}
        busy={commandPending}
        onClose={() => setScopeOpen(false)}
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
