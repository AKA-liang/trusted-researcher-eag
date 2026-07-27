from pathlib import Path


FRONTEND = Path(__file__).parents[2] / "frontend" / "src"


def test_task_workspace_is_wired_to_navigation_and_resource_loader() -> None:
    app = (FRONTEND / "App.jsx").read_text(encoding="utf-8")
    resources = (FRONTEND / "hooks" / "useResearchResources.js").read_text(
        encoding="utf-8"
    )
    api = (FRONTEND / "api" / "research.js").read_text(encoding="utf-8")

    assert 'id: "workspace", label: "任务数据"' in app
    assert "<TaskDataWorkspace" in app
    assert "workspace: fetchTaskWorkspace" in resources
    assert "Promise.all([" in api
    assert "fetchTaskDatasetRecords" in api


def test_task_workspace_exposes_versions_pagination_and_analysis_failures() -> None:
    component = (
        FRONTEND / "components" / "TaskDataWorkspace.jsx"
    ).read_text(encoding="utf-8")

    assert "数据版本" in component
    assert "上一页" in component and "下一页" in component
    assert "未采用的方法与原因" in component
    assert "run.error_code" in component
    assert "provenance" in component
    assert "quality" in component


def test_unpublished_report_is_not_presented_as_a_complete_answer() -> None:
    component = (
        FRONTEND / "components" / "ReportViewer.jsx"
    ).read_text(encoding="utf-8")

    assert "Research Review Draft" in component
    assert "已验证片段（非完整答案）" in component
    assert "整份报告仍有阻塞缺口，不能视为对原问题的完整答案" in component


def test_overview_heartbeat_and_signal_share_one_grid_row() -> None:
    app = (FRONTEND / "App.jsx").read_text(encoding="utf-8")
    styles = (FRONTEND / "styles.css").read_text(encoding="utf-8")

    stack_start = app.index('<div className="research-stage-stack">')
    heartbeat = app.index('className="plan-heartbeat"', stack_start)
    signal = app.index("<SignalStage", heartbeat)
    stack_end = app.index("</div>", signal)

    assert stack_start < heartbeat < signal < stack_end
    assert ".research-stage-stack {" in styles
    assert "grid-template-rows: auto minmax(0, 1fr);" in styles
    assert "width: calc(100vw - 44px);" not in styles


def test_scope_dialog_surfaces_stalled_jobs_and_supports_retry() -> None:
    component = (
        FRONTEND / "components" / "ScopeDialog.jsx"
    ).read_text(encoding="utf-8")
    api = (FRONTEND / "api" / "research.js").read_text(encoding="utf-8")

    assert 'result.run_state === "failed" || result.run_state === "created"' in component
    assert "重新生成范围卡" in component
    assert "retryResearchScope(taskId)" in component
    assert "/scope/retry" in api


def test_scope_dialog_never_reuses_a_card_from_another_task() -> None:
    app = (FRONTEND / "App.jsx").read_text(encoding="utf-8")
    component = (
        FRONTEND / "components" / "ScopeDialog.jsx"
    ).read_text(encoding="utf-8")

    assert 'key={taskId || snapshot.taskId || "scope-dialog"}' in app
    assert "setCard(null);" in component
    assert "loadedTaskId === taskId ? card : null" in component
    assert "actionLockRef.current" in component
