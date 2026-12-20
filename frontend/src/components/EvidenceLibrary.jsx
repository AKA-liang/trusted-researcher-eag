import { useDeferredValue, useMemo, useState } from "react";
import {
  ArrowSquareOut,
  CheckCircle,
  FileText,
  MagnifyingGlass,
  MapPin,
  Quotes,
  WarningCircle,
} from "@phosphor-icons/react";

const sourceTypeLabels = {
  official_filing: "官方申报",
  official_product: "官方资料",
  official_policy: "官方政策",
  regulatory_filing: "监管申报",
  independent_journalism: "独立媒体",
  independent_analysis: "独立分析",
  market_data: "市场数据",
  unknown: "待分类",
};

const signalLabels = {
  primary: "一手证据",
  secondary: "二手证据",
  independent: "独立来源",
  first_party: "第一方",
  confirmed: "已复核",
};

const conflictLabels = {
  high: "高风险",
  medium: "中风险",
  low: "低风险",
  unknown: "未知",
};

const relationLabels = {
  supports: "支持",
  qualifies: "限定",
  contradicts: "反驳",
  counterevidence: "反证",
};

const hiddenLocatorFields = new Set(["exact_quote", "prefix", "suffix"]);

function asList(value) {
  return Array.isArray(value) ? value : [];
}

function printableValue(value) {
  if (Array.isArray(value)) return value.join(", ");
  if (value && typeof value === "object") return JSON.stringify(value);
  if (value === null || value === undefined || value === "") return "—";
  return String(value);
}

function locatorTitle(locator) {
  if (!locator?.kind) return "未提供结构化定位";
  if (locator.kind === "pdf_page_region") return `PDF 第 ${locator.page_number ?? "?"} 页`;
  if (locator.kind === "html_dom") return "HTML DOM";
  if (locator.kind === "text_line") return `文本第 ${locator.line ?? "?"} 行`;
  if (locator.kind === "text_offset") {
    return `文本偏移 ${locator.text_start ?? "?"}–${locator.text_end ?? "?"}`;
  }
  return locator.kind;
}

function ReviewBadge({ source }) {
  if (source.needs_review) {
    return (
      <span className="reviewed-badge is-attention">
        <WarningCircle size={15} /> 待复核
      </span>
    );
  }
  if (source.review_status === "confirmed") {
    return (
      <span className="reviewed-badge">
        <CheckCircle size={15} /> 已复核
      </span>
    );
  }
  return <span className="reviewed-badge is-muted">未复核</span>;
}

function EvidenceSpan({ span, index }) {
  const locatorEntries = Object.entries(span.locator || {}).filter(
    ([key]) => !hiddenLocatorFields.has(key),
  );
  return (
    <section className="evidence-span">
      <header>
        <span>#{index + 1} · Claim {span.claim_id || "—"}</span>
        <strong>{relationLabels[span.relation] || span.relation || "关系未标注"}</strong>
      </header>
      <dl>
        <div>
          <dt>Block ID</dt>
          <dd><code>{span.block_id || "—"}</code></dd>
        </div>
        <div>
          <dt>Raw Artifact</dt>
          <dd><code>{span.raw_artifact_id || "—"}</code></dd>
        </div>
      </dl>
      <details className="locator-details">
        <summary><MapPin size={15} /> {locatorTitle(span.locator)}</summary>
        {locatorEntries.length ? (
          <dl className="locator-grid">
            {locatorEntries.map(([key, value]) => (
              <div key={key}>
                <dt>{key}</dt>
                <dd><code>{printableValue(value)}</code></dd>
              </div>
            ))}
          </dl>
        ) : <p>该证据未提供可展示的 locator 元数据。</p>}
      </details>
      {span.exact_quote ? <blockquote>{span.exact_quote}</blockquote> : null}
    </section>
  );
}

export function EvidenceLibrary({ evidence }) {
  const [query, setQuery] = useState("");
  const [sourceType, setSourceType] = useState("all");
  const [reviewFilter, setReviewFilter] = useState("all");
  const [conflictFilter, setConflictFilter] = useState("all");
  const deferredQuery = useDeferredValue(query.trim().toLowerCase());
  const sources = asList(evidence?.sources);
  const typeOptions = useMemo(
    () => Object.keys(evidence?.type_counts || {}),
    [evidence?.type_counts],
  );
  const conflictOptions = useMemo(
    () => Object.keys(evidence?.conflict_counts || {}),
    [evidence?.conflict_counts],
  );
  const visibleSources = useMemo(
    () => sources.filter((source) => {
      const claimIds = asList(source.claim_ids);
      const blockIds = asList(source.block_ids);
      const spans = asList(source.evidence_spans);
      const matchesType = sourceType === "all" || source.source_type === sourceType;
      const matchesConflict = conflictFilter === "all"
        || (source.conflict_risk || "unknown") === conflictFilter;
      const matchesReview = reviewFilter === "all"
        || (reviewFilter === "needs_review" && source.needs_review)
        || (
          reviewFilter === "confirmed"
          && source.review_status === "confirmed"
          && !source.needs_review
        )
        || (
          reviewFilter === "unreviewed"
          && source.review_status !== "confirmed"
          && !source.needs_review
        );
      const haystack = [
        source.id,
        source.domain,
        source.url,
        source.raw_artifact_id,
        source.parsed_blocks_artifact_id,
        source.independence_cluster,
        ...claimIds,
        ...blockIds,
        ...asList(source.dimension_ids),
        ...asList(source.intents),
        ...spans.map((span) => JSON.stringify(span.locator || {})),
      ].filter(Boolean).join(" ").toLowerCase();
      return matchesType
        && matchesConflict
        && matchesReview
        && (!deferredQuery || haystack.includes(deferredQuery));
    }),
    [conflictFilter, deferredQuery, reviewFilter, sourceType, sources],
  );

  return (
    <section className="detail-surface evidence-library" aria-labelledby="evidence-title">
      <header className="detail-heading">
        <div>
          <span>Evidence Library</span>
          <h2 id="evidence-title">证据库</h2>
          <p>审阅来源、证据块和可回放定位，不把搜索摘要当作证据。</p>
        </div>
        <div className="detail-metrics">
          <span><strong>{evidence?.total || 0}</strong> 个可回放来源</span>
          <span><strong>{evidence?.linked_to_claims || 0}</strong> 个进入结论链</span>
          <span className={evidence?.needs_review_count ? "is-attention" : ""}>
            <strong>{evidence?.needs_review_count || 0}</strong> 个待复核
          </span>
        </div>
      </header>

      <div className="evidence-toolbar">
        <label className="search-field">
          <MagnifyingGlass size={18} />
          <input
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索域名、Claim、Block 或 Locator"
          />
        </label>
        <label className="filter-field">
          来源类型
          <select value={sourceType} onChange={(event) => setSourceType(event.target.value)}>
            <option value="all">全部类型</option>
            {typeOptions.map((type) => (
              <option value={type} key={type}>{sourceTypeLabels[type] || type}</option>
            ))}
          </select>
        </label>
        <label className="filter-field">
          复核状态
          <select value={reviewFilter} onChange={(event) => setReviewFilter(event.target.value)}>
            <option value="all">全部状态</option>
            <option value="needs_review">待复核</option>
            <option value="confirmed">已复核</option>
            <option value="unreviewed">未复核</option>
          </select>
        </label>
        <label className="filter-field">
          冲突风险
          <select value={conflictFilter} onChange={(event) => setConflictFilter(event.target.value)}>
            <option value="all">全部风险</option>
            {conflictOptions.map((risk) => (
              <option value={risk} key={risk}>{conflictLabels[risk] || risk}</option>
            ))}
          </select>
        </label>
        <span className="result-count">显示 {visibleSources.length} / {evidence?.total || 0}</span>
      </div>

      <div className="evidence-grid">
        {visibleSources.map((source) => {
          const spans = asList(source.evidence_spans);
          const claimIds = asList(source.claim_ids);
          const dimensions = asList(source.dimension_ids);
          return (
            <article
              className={`source-card${source.needs_review ? " needs-review" : ""}`}
              key={source.id}
            >
              <header>
                <span className="source-card-icon"><FileText size={21} /></span>
                <div>
                  <h3>{source.domain || "未知来源"}</h3>
                  {source.url ? (
                    <a href={source.url} target="_blank" rel="noreferrer">
                      打开原始来源 <ArrowSquareOut size={14} />
                    </a>
                  ) : <span className="source-unavailable">原始来源链接不可用</span>}
                </div>
                <ReviewBadge source={source} />
              </header>
              <div className="signal-badges">
                <span>{sourceTypeLabels[source.source_type] || source.source_type || "待分类"}</span>
                <span>{signalLabels[source.directness] || source.directness || "直接性未知"}</span>
                <span>{signalLabels[source.independence] || source.independence || "独立性未知"}</span>
                <span className={`risk-${source.conflict_risk || "unknown"}`}>
                  冲突风险：{conflictLabels[source.conflict_risk] || source.conflict_risk || "未知"}
                </span>
              </div>
              <p className="source-url">{source.url || "—"}</p>
              <div className="source-links">
                <span>覆盖维度：{dimensions.join("、") || "—"}</span>
                <span>关联结论：{claimIds.join("、") || "未进入最终结论"}</span>
                <span>证据块：{source.block_count ?? spans.length}</span>
              </div>

              <details className="source-metadata">
                <summary>来源与固化元数据</summary>
                <dl>
                  <div><dt>Source ID</dt><dd><code>{source.id || "—"}</code></dd></div>
                  <div><dt>Raw Artifact</dt><dd><code>{source.raw_artifact_id || "—"}</code></dd></div>
                  <div><dt>Parsed Blocks</dt><dd><code>{source.parsed_blocks_artifact_id || "—"}</code></dd></div>
                  <div><dt>Independence Cluster</dt><dd><code>{source.independence_cluster || "—"}</code></dd></div>
                  <div>
                    <dt>分类</dt>
                    <dd>
                      {source.classification_method || "—"}
                      {source.classification_confidence != null
                        ? ` · ${Math.round(source.classification_confidence * 100)}%`
                        : ""}
                    </dd>
                  </div>
                  <div><dt>时效性</dt><dd>{source.timeliness || "—"}</dd></div>
                </dl>
              </details>

              {spans.length ? (
                <details className="quote-details">
                  <summary>
                    <Quotes size={16} /> 审阅证据块与 Locator（{spans.length}）
                  </summary>
                  <div className="evidence-span-list">
                    {spans.map((span, index) => (
                      <EvidenceSpan
                        span={span}
                        index={index}
                        key={`${span.claim_id || "claim"}-${span.block_id || index}`}
                      />
                    ))}
                  </div>
                </details>
              ) : null}
            </article>
          );
        })}
      </div>
      {!visibleSources.length
        ? <div className="empty-state">没有符合当前搜索、冲突风险和复核状态的证据来源。</div>
        : null}
    </section>
  );
}
