import { useMemo } from "react";
import {
  ArrowLeft,
  ArrowSquareOut,
  CheckCircle,
  DownloadSimple,
  Printer,
  Quotes,
  ShieldCheck,
  Warning,
} from "@phosphor-icons/react";

const confidenceLabels = { high: "高", moderate: "中", low: "低" };

export function ReportViewer({ report, markdownUrl, onBack }) {
  const groupedClaims = useMemo(() => {
    const groups = new Map();
    for (const claim of report.claims) {
      const key = claim.dimension_id || "other";
      if (!groups.has(key)) groups.set(key, { label: claim.dimension_label || "其他结论", claims: [] });
      groups.get(key).claims.push(claim);
    }
    return [...groups.entries()];
  }, [report.claims]);
  const gate = report.publication_gate || {};

  return (
    <article className="detail-surface report-viewer" aria-labelledby="report-title">
      <header className="report-toolbar">
        <button type="button" className="text-button" onClick={onBack}><ArrowLeft size={17} /> 返回研究任务</button>
        <div>
          {report.markdown_available ? (
            <a className="button-secondary" href={markdownUrl} target="_blank" rel="noreferrer">
              <DownloadSimple size={17} /> 打开 Markdown
            </a>
          ) : null}
          <button type="button" className="button-secondary" onClick={() => window.print()}>
            <Printer size={17} /> 打印 / 保存 PDF
          </button>
        </div>
      </header>

      <section className="report-hero">
        <span className="report-kicker">
          {gate.passed ? "Verified Research Report" : "Research Review Draft"}
        </span>
        <h2 id="report-title">{report.question}</h2>
        <p>截至 {report.as_of} · 生成于 {new Date(report.generated_at).toLocaleString("zh-CN", { hour12: false })}</p>
        <div className="gate-card">
          <ShieldCheck size={28} weight="duotone" />
          <div>
            <strong>{gate.passed ? "发布门禁已通过" : "报告尚未通过发布门禁"}</strong>
            <span>{gate.accepted_claim_count || report.claim_count} 条结论通过 · {gate.rejected_claim_count || 0} 条候选被拒绝 · {gate.blocking_gap_count || 0} 个阻塞缺口</span>
          </div>
        </div>
      </section>

      <section className="report-answer-first" aria-labelledby="answer-first-title">
        <div>
          <span>{gate.passed ? "ANSWER FIRST" : "VERIFIED FRAGMENTS"}</span>
          <h3 id="answer-first-title">
            {gate.passed ? "先说结论" : "已验证片段（非完整答案）"}
          </h3>
          <ol>
            {report.claims.slice(0, 4).map((claim) => (
              <li key={claim.id}>
                <p>{claim.statement}</p>
                <small>
                  {claim.id} · {claim.evidence_count} 条证据 · {claim.independent_domain_count} 个独立域
                </small>
              </li>
            ))}
          </ol>
        </div>
        <aside>
          <span>READ WITH</span>
          <h3>必须同时看到的边界</h3>
          <strong>{report.contradictions.length} 条争议 · {report.unresolved_gaps.length} 个未解缺口</strong>
          <p>
            {gate.passed
              ? "结论只覆盖已通过发布门槛的 Claim。反证、限定条件和证据不足项不会被压缩进确定性表述。"
              : "以下 Claim 仅表示单条证据门禁已通过；整份报告仍有阻塞缺口，不能视为对原问题的完整答案。"}
          </p>
          <a href="#report-risks">查看争议与未知项</a>
        </aside>
      </section>

      <section className="report-section">
        <div className="section-title">
          <span>01</span>
          <div>
            <h3>{gate.passed ? "核心结论" : "已通过单条门禁的 Claim"}</h3>
            <p>每条 Claim 均可展开到原始来源和精确引用。</p>
          </div>
        </div>
        {groupedClaims.map(([dimensionId, group]) => (
          <section className="claim-group" key={dimensionId}>
            <header><span>{dimensionId}</span><h4>{group.label}</h4><b>{group.claims.length} 条</b></header>
            {group.claims.map((claim) => (
              <article className="claim-card" key={claim.id}>
                <div className="claim-meta">
                  <code>{claim.id}</code>
                  <span>{claim.claim_type || "fact"}</span>
                  <span>证据强度：{confidenceLabels[claim.confidence] || claim.confidence || "未标注"}</span>
                  <span>{claim.independent_domain_count} 个独立域</span>
                </div>
                <p className="claim-statement">{claim.statement}</p>
                {claim.qualifiers.length ? <p className="claim-qualifiers">适用边界：{claim.qualifiers.join("；")}</p> : null}
                <details className="claim-evidence">
                  <summary><Quotes size={17} /> 查看 {claim.evidence_count} 条证据</summary>
                  {claim.evidence.map((evidence, index) => (
                    <article key={`${claim.id}-${evidence.block_id || index}`}>
                      <header>
                        <span>{evidence.relation === "supports" ? <CheckCircle size={16} /> : <Warning size={16} />}{evidence.relation || "context"}</span>
                        <a href={evidence.source_url} target="_blank" rel="noreferrer">
                          {evidence.domain || "打开来源"} <ArrowSquareOut size={13} />
                        </a>
                      </header>
                      <blockquote>{evidence.exact_quote || "该任务的原文证据受访问策略保护。"}</blockquote>
                      <footer>{evidence.source_type || "来源类型未知"} · {evidence.directness || "直接性未知"} · {evidence.independence || "独立性未知"}</footer>
                    </article>
                  ))}
                </details>
              </article>
            ))}
          </section>
        ))}
      </section>

      <section className="report-section report-risks" id="report-risks">
        <div className="section-title"><span>02</span><div><h3>争议与未知项</h3><p>无法消解的冲突和非阻塞缺口被明确保留。</p></div></div>
        <div className="risk-grid">
          <div>
            <h4>争议边界 · {report.contradictions.length}</h4>
            {report.contradictions.map((item) => (
              <article key={item.claim_id}>
                <strong>{item.claim_id} · {item.decision}</strong>
                <p>{item.rationale_summary}</p>
              </article>
            ))}
          </div>
          <div>
            <h4>未解决缺口 · {report.unresolved_gaps.length}</h4>
            {report.unresolved_gaps.map((item, index) => (
              <article key={`${item.claim_id || item.dimension_id}-${index}`}>
                <strong>{item.dimension_id} · {item.kind}</strong>
                <p>{item.reason}</p>
              </article>
            ))}
          </div>
        </div>
      </section>

      <section className="report-section methodology-section">
        <div className="section-title"><span>03</span><div><h3>方法与审计</h3><p>报告正文由通过门禁的 Claim 确定性组装。</p></div></div>
        <ol>{report.methodology.map((item) => <li key={item}>{item}</li>)}</ol>
      </section>
    </article>
  );
}
