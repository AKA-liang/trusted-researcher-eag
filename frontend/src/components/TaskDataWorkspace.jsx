import {
  BracketsCurly,
  CaretLeft,
  CaretRight,
  ChartLineUp,
  CheckCircle,
  Database,
  GitBranch,
  Table,
  Warning,
  XCircle,
} from "@phosphor-icons/react";
import {
  startTransition,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { fetchTaskDatasetRecords } from "../api/research.js";

const datasetKindLabels = {
  artifact_catalog: "制品目录",
  source_inventory: "来源清单",
  evidence_blocks: "证据块",
  research_dimensions: "研究维度",
  claims: "已验证主张",
  conflicts: "冲突与边界",
  wiki_pages: "知识页",
  analysis_result: "分析结果",
  custom: "自定义数据",
};

const methodLabels = {
  evidence_triangulation: "证据三角验证",
  source_independence: "来源独立性",
  temporal_sequence: "时间序列",
  quantitative_inventory: "数值事实盘点",
  comparison_frame: "比较框架",
  contradiction_boundary: "冲突与边界",
  causal_hypothesis_map: "因果假设图",
  scenario_boundary: "情景边界",
  tabular_diagnostics: "表格诊断",
};

const profileLabels = {
  source_count: "来源",
  evidence_block_count: "证据块",
  dimension_count: "研究维度",
  language_count: "语言",
  date_mention_count: "日期",
  numeric_mention_count: "数值",
  counterevidence_block_count: "反证块",
  limitation_block_count: "限制块",
};

const statusLabels = {
  ready: "可查询",
  superseded: "历史版本",
  degraded: "存在缺口",
  failed: "失败",
  completed: "已完成",
  completed_with_gaps: "完成但有缺口",
  skipped: "已跳过",
  running: "运行中",
  planned: "等待执行",
};

function formatDate(value) {
  if (!value) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(new Date(value));
}

function formatValue(value, maximum = 150) {
  if (value === null || value === undefined || value === "") return "—";
  const text =
    typeof value === "string" ? value : JSON.stringify(value, null, 0);
  return text.length > maximum ? `${text.slice(0, maximum)}…` : text;
}

function StatusMark({ status }) {
  const normalized = status || "unknown";
  const Icon =
    normalized === "completed" || normalized === "ready"
      ? CheckCircle
      : normalized === "failed"
        ? XCircle
        : Warning;
  return (
    <span className={`workspace-status status-${normalized}`}>
      <Icon size={14} weight="bold" />
      {statusLabels[normalized] || normalized}
    </span>
  );
}

function useDatasetPage({ taskId, selection }) {
  const cacheRef = useRef(new Map());
  const [state, setState] = useState({
    status: "idle",
    data: null,
    error: null,
  });

  useEffect(() => {
    cacheRef.current.clear();
  }, [taskId]);

  useEffect(() => {
    if (!taskId || !selection?.logicalName) return undefined;
    const cacheKey = [
      selection.logicalName,
      selection.version,
      selection.limit,
      selection.offset,
    ].join(":");
    const cached = cacheRef.current.get(cacheKey);
    if (cached) {
      setState({ status: "ready", data: cached, error: null });
      return undefined;
    }
    const controller = new AbortController();
    setState((current) => ({
      status: "loading",
      data: current.data,
      error: null,
    }));
    fetchTaskDatasetRecords(taskId, selection.logicalName, {
      version: selection.version,
      limit: selection.limit,
      offset: selection.offset,
      signal: controller.signal,
    })
      .then((data) => {
        cacheRef.current.set(cacheKey, data);
        setState({ status: "ready", data, error: null });
      })
      .catch((error) => {
        if (error.name !== "AbortError") {
          setState({ status: "error", data: null, error });
        }
      });
    return () => controller.abort();
  }, [selection, taskId]);

  return state;
}

function DatasetExplorer({ catalog, taskId }) {
  const versionsByName = useMemo(() => {
    const grouped = new Map();
    for (const dataset of catalog.datasets || []) {
      const versions = grouped.get(dataset.logical_name) || [];
      versions.push(dataset);
      grouped.set(dataset.logical_name, versions);
    }
    for (const versions of grouped.values()) {
      versions.sort((left, right) => right.version - left.version);
    }
    return grouped;
  }, [catalog.datasets]);
  const logicalNames = useMemo(
    () =>
      [...versionsByName.keys()].sort((left, right) => {
        const leftLatest = versionsByName.get(left)[0];
        const rightLatest = versionsByName.get(right)[0];
        return (
          leftLatest.dataset_kind.localeCompare(rightLatest.dataset_kind) ||
          left.localeCompare(right)
        );
      }),
    [versionsByName],
  );
  const [logicalName, setLogicalName] = useState(logicalNames[0] || "");
  const [version, setVersion] = useState(
    versionsByName.get(logicalNames[0])?.[0]?.version || 1,
  );
  const [offset, setOffset] = useState(0);
  const limit = 25;

  useEffect(() => {
    if (!versionsByName.has(logicalName)) {
      const nextName = logicalNames[0] || "";
      setLogicalName(nextName);
      setVersion(versionsByName.get(nextName)?.[0]?.version || 1);
      setOffset(0);
    }
  }, [logicalName, logicalNames, versionsByName]);

  const selection = useMemo(
    () => ({ logicalName, version, limit, offset }),
    [logicalName, offset, version],
  );
  const page = useDatasetPage({ taskId, selection });
  const selectedVersions = versionsByName.get(logicalName) || [];
  const selectedDataset =
    selectedVersions.find((item) => item.version === version) ||
    selectedVersions[0];
  const pageData = page.data;
  const hasPrevious = offset > 0;
  const hasNext = Boolean(pageData && offset + pageData.records.length < pageData.row_count);

  const chooseDataset = (name) => {
    const nextVersion = versionsByName.get(name)?.[0]?.version || 1;
    startTransition(() => {
      setLogicalName(name);
      setVersion(nextVersion);
      setOffset(0);
    });
  };

  if (!logicalNames.length) {
    return <div className="empty-state">这个任务还没有可查询的数据集。</div>;
  }

  return (
    <div className="dataset-explorer">
      <aside className="dataset-index" aria-label="任务数据集">
        <header>
          <Database size={18} />
          <strong>数据集</strong>
          <span>{logicalNames.length}</span>
        </header>
        <div>
          {logicalNames.map((name) => {
            const latest = versionsByName.get(name)[0];
            return (
              <button
                type="button"
                key={name}
                className={logicalName === name ? "is-active" : ""}
                onClick={() => chooseDataset(name)}
              >
                <span className="dataset-icon"><Table size={16} /></span>
                <span>
                  <strong>{name}</strong>
                  <small>
                    {datasetKindLabels[latest.dataset_kind] || latest.dataset_kind}
                    {" · "}
                    {latest.row_count} 行
                  </small>
                </span>
                <em>v{latest.version}</em>
              </button>
            );
          })}
        </div>
      </aside>

      <section className="dataset-detail" aria-live="polite">
        <header className="dataset-detail-header">
          <div>
            <span>{datasetKindLabels[selectedDataset?.dataset_kind] || "任务数据"}</span>
            <h3>{logicalName}</h3>
            <p>
              {selectedDataset?.row_count || 0} 行 · 建立于{" "}
              {formatDate(selectedDataset?.created_at)}
            </p>
          </div>
          <div className="dataset-version-tools">
            <label>
              数据版本
              <select
                value={version}
                onChange={(event) => {
                  setVersion(Number(event.target.value));
                  setOffset(0);
                }}
              >
                {selectedVersions.map((item) => (
                  <option value={item.version} key={item.dataset_id}>
                    v{item.version} · {statusLabels[item.status] || item.status}
                  </option>
                ))}
              </select>
            </label>
            <StatusMark status={selectedDataset?.status} />
          </div>
        </header>

        <div className="dataset-schema-strip">
          <span>
            <BracketsCurly size={15} />
            字段{" "}
            {Object.keys(selectedDataset?.schema_definition?.fields || {}).length}
          </span>
          <span>SHA-256 · {selectedDataset?.content_sha256?.slice(0, 12) || "—"}</span>
          <span>制品 · {selectedDataset?.data_artifact_id?.slice(0, 8) || "—"}</span>
        </div>

        {page.status === "error" ? (
          <div className="dataset-inline-state is-error">
            <Warning size={18} />
            {page.error?.message || "数据记录加载失败"}
          </div>
        ) : null}
        {page.status === "loading" && !pageData ? (
          <div className="dataset-inline-state">正在读取数据记录…</div>
        ) : null}
        {pageData ? (
          <>
            <div className={`record-table-wrap ${page.status === "loading" ? "is-refreshing" : ""}`}>
              <table className="record-table">
                <thead>
                  <tr>
                    <th>记录键</th>
                    <th>内容预览</th>
                    <th>来源与质量</th>
                    <th>写入时间</th>
                  </tr>
                </thead>
                <tbody>
                  {pageData.records.map((row) => (
                    <tr key={row.record_key}>
                      <td>
                        <code>{row.record_key}</code>
                      </td>
                      <td>
                        <span className="record-preview">{formatValue(row.record)}</span>
                        <details>
                          <summary>查看完整记录</summary>
                          <div className="record-json-grid">
                            <section>
                              <strong>record</strong>
                              <pre>{JSON.stringify(row.record, null, 2)}</pre>
                            </section>
                            <section>
                              <strong>provenance</strong>
                              <pre>{JSON.stringify(row.provenance, null, 2)}</pre>
                            </section>
                            <section>
                              <strong>quality</strong>
                              <pre>{JSON.stringify(row.quality, null, 2)}</pre>
                            </section>
                          </div>
                        </details>
                      </td>
                      <td>
                        <span>{formatValue(row.provenance, 80)}</span>
                        <small>{formatValue(row.quality, 80)}</small>
                      </td>
                      <td>{formatDate(row.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {!pageData.records.length ? (
                <div className="empty-state">这个版本没有记录。</div>
              ) : null}
            </div>
            <footer className="dataset-pagination">
              <span>
                {pageData.row_count
                  ? `${offset + 1}–${Math.min(offset + limit, pageData.row_count)} / ${pageData.row_count}`
                  : "0 条记录"}
              </span>
              <div>
                <button
                  type="button"
                  disabled={!hasPrevious}
                  onClick={() => setOffset((current) => Math.max(0, current - limit))}
                  aria-label="上一页"
                >
                  <CaretLeft size={16} />
                </button>
                <button
                  type="button"
                  disabled={!hasNext}
                  onClick={() => setOffset((current) => current + limit)}
                  aria-label="下一页"
                >
                  <CaretRight size={16} />
                </button>
              </div>
            </footer>
          </>
        ) : null}
      </section>
    </div>
  );
}

function AnalysisExplorer({ analysis }) {
  const plans = analysis.plans || [];
  const [planId, setPlanId] = useState(plans[plans.length - 1]?.plan_id || "");
  const selectedPlan =
    plans.find((item) => item.plan_id === planId) || plans[plans.length - 1];
  const planValue = selectedPlan?.plan || {};
  const runsByStep = useMemo(
    () =>
      new Map(
        (analysis.runs || [])
          .filter((run) => run.plan_id === selectedPlan?.plan_id)
          .map((run) => [run.step_id, run]),
      ),
    [analysis.runs, selectedPlan?.plan_id],
  );
  const profile = selectedPlan?.data_profile || {};

  if (!selectedPlan) {
    return <div className="empty-state">任务数据库已经建立，分析计划尚未运行。</div>;
  }

  return (
    <div className="analysis-explorer">
      <header className="analysis-plan-header">
        <div>
          <span>Analysis Plan</span>
          <h3>分析计划 v{selectedPlan.version}</h3>
          <p>
            {selectedPlan.planner_kind === "model_refined"
              ? `${selectedPlan.planner_provider} · ${selectedPlan.planner_model} 语义规划，确定性门禁复核`
              : "确定性降级计划"}
          </p>
        </div>
        <div>
          <label>
            计划版本
            <select value={selectedPlan.plan_id} onChange={(event) => setPlanId(event.target.value)}>
              {[...plans].reverse().map((plan) => (
                <option value={plan.plan_id} key={plan.plan_id}>
                  v{plan.version} · {statusLabels[plan.status] || plan.status}
                </option>
              ))}
            </select>
          </label>
          <StatusMark status={selectedPlan.status} />
        </div>
      </header>

      <div className="analysis-profile">
        {Object.entries(profileLabels).map(([key, label]) => (
          <span key={key}>
            <strong>{profile[key] ?? 0}</strong>
            {label}
          </span>
        ))}
      </div>

      <div className="analysis-method-list">
        {(planValue.steps || []).map((step) => {
          const run = runsByStep.get(step.id);
          return (
            <article className="analysis-method" key={step.id}>
              <span className="analysis-step-id">{step.id}</span>
              <div className="analysis-method-copy">
                <header>
                  <div>
                    <h4>{methodLabels[step.method] || step.method}</h4>
                    <code>{step.method}</code>
                  </div>
                  <StatusMark status={run?.status || "planned"} />
                </header>
                <p>{step.objective}</p>
                <dl>
                  <div>
                    <dt>选择原因</dt>
                    <dd>{step.rationale}</dd>
                  </div>
                  <div>
                    <dt>输入数据集</dt>
                    <dd>{(step.input_datasets || []).join("、")}</dd>
                  </div>
                  <div>
                    <dt>验证规则</dt>
                    <dd>{(step.validation_rules || []).join(" · ")}</dd>
                  </div>
                </dl>
                {run ? (
                  <footer>
                    <span>输出：{step.output_kind}</span>
                    <span>结果行：{run.result_summary?.row_count ?? 0}</span>
                    {run.result_artifact_id ? (
                      <span>制品：{run.result_artifact_id.slice(0, 8)}</span>
                    ) : null}
                    {run.error_code ? <strong>错误：{run.error_code}</strong> : null}
                  </footer>
                ) : null}
              </div>
            </article>
          );
        })}
      </div>

      {(planValue.rejected_methods || []).length ? (
        <details className="rejected-methods">
          <summary>
            未采用的方法与原因（{planValue.rejected_methods.length}）
          </summary>
          <div>
            {planValue.rejected_methods.map((item) => (
              <article key={`${item.method}-${item.reason}`}>
                <strong>{methodLabels[item.method] || item.method}</strong>
                <p>{item.reason}</p>
              </article>
            ))}
          </div>
        </details>
      ) : null}
    </div>
  );
}

export function TaskDataWorkspace({ workspace, taskId }) {
  const [section, setSection] = useState("datasets");
  const datasets = workspace.catalog.datasets || [];
  const latestDatasetCount = new Set(datasets.map((item) => item.logical_name)).size;
  const plans = workspace.analysis.plans || [];
  const runs = workspace.analysis.runs || [];

  return (
    <section className="detail-surface task-data-workspace" aria-labelledby="workspace-title">
      <header className="detail-heading">
        <div>
          <span>Task Database</span>
          <h2 id="workspace-title">任务数据库</h2>
          <p>查看这个任务实际保存的数据、历史版本、分析选择和每一步运行结果。</p>
        </div>
        <div className="detail-metrics">
          <span>
            <strong>{latestDatasetCount}</strong> 个逻辑数据集
          </span>
          <span>
            <strong>{plans.length}</strong> 个分析计划
          </span>
          <span>
            <strong>{runs.length}</strong> 次方法运行
          </span>
        </div>
      </header>

      <nav className="workspace-tabs" aria-label="任务数据库视图">
        <button
          type="button"
          className={section === "datasets" ? "is-active" : ""}
          onClick={() => setSection("datasets")}
        >
          <Database size={17} />
          数据集与版本
        </button>
        <button
          type="button"
          className={section === "analysis" ? "is-active" : ""}
          onClick={() => setSection("analysis")}
        >
          <ChartLineUp size={17} />
          分析过程
        </button>
        <span>
          <GitBranch size={15} />
          PostgreSQL 查询投影 · MinIO 不可变制品
        </span>
      </nav>

      {section === "datasets" ? (
        <DatasetExplorer catalog={workspace.catalog} taskId={taskId} />
      ) : (
        <AnalysisExplorer analysis={workspace.analysis} />
      )}
    </section>
  );
}
