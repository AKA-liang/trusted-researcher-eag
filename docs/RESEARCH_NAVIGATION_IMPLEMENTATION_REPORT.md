# 研究导航层实施报告

日期：2026-07-20  
任务：Cursor Teams / Privacy Mode 纵向验证  
任务 ID：`44a08bf8-f512-4660-bc5c-76f2593612be`

## 1. 结论

已把通用网页检索工具中对本项目有价值的能力抽象为内部 `ResearchNavigator`，但没有依赖 Codex 网页工具或 `agent-reach`。导航层负责把已保存、可回放的网页正文进一步组织为主题块、页面内命中、上游来源线索、版本对比和后续获取路由；搜索摘要、链接文字和导航元数据继续明确标记为非证据。

Cursor 冻结任务的 6 个主题全部取得候选正文块：价格、Privacy Mode、训练、留存、审计和索引存储。共选择 36 个正文块，生成 100 条后续线索；官方/主体一手来源在排序中优先。`cursor.com/security` 与 `cursor.com/en-US/security` 的冻结版本均解析为 46 个块，Jaccard 为 1.0，未发现内容差异。

## 2. 借鉴并实现的能力

| 网页研究能力 | 项目内实现 | 证据边界 |
|---|---|---|
| 查询分解 | 按研究主题、Claim 和页面块分别匹配 | 主题命中只是导航，不自动成为 EvidenceSpan |
| 打开结果页后查找正文 | 保留标题上下文、块 ID、来源 URL 和主题命中 | 只有已保存正文块可被引用 |
| 追踪官方、上游和规范链接 | 提取 canonical、锚文本、出站 URL 与来源角色 | 锚文本明确标记 `link_text_is_evidence=false` |
| 同页/多版本比较 | 对页面版本计算块数、共同块和 Jaccard | 差异只生成调查线索，需回到原文取证 |
| HTML、结构化数据和 PDF 分流 | 生成 `safe_http_then_browser`、`safe_http_structured`、`pdf_extract_and_render` 路由 | PDF 必须同时抽取和渲染核验；本轮没有命中 PDF |
| 官方来源优先 | `subject_primary` 和 `upstream_primary` 加权 | 官方自述不等于独立验证 |

## 3. 交付物

- `src/trusted_researcher/acquisition/document_links.py`：canonical 与锚点感知链接提取。
- `src/trusted_researcher/navigation/`：主题契约、正文块选择、后续线索、版本比较和路由建议。
- `evals/navigation/cursor_navigation_v0.1.json`：冻结导航规范。
- `evals/navigation/cursor-navigation-result-v0.1.json`：可重复导航结果。
- `tests/acquisition/test_document_links.py`、`tests/navigation/test_navigator.py`：证据边界、来源排序、版本比较和 PDF 路由测试。

## 4. 对后续工作的影响

F4 不再把整批来源或搜索摘要直接交给模型，而是消费导航层选择的、带稳定 `block_id` 的最小正文块。这个分层同时降低无关上下文、保留来源血缘，并为 F5 的检查点恢复提供自然边界。

