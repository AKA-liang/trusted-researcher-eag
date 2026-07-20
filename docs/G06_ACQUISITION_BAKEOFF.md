# G06 信息发现供应商 Bake-off v0.2

日期：2026-07-17

## 结论

G06 当前推荐：

1. **Exa：英文官方文档主发现源。**
2. **本地 SearXNG：第二发现源、互补召回和故障降级。**
3. **Bocha：不进入英文 G06 主路由，保留给中文查询组重新评测。**
4. **Brave：本次无法评价质量；账户对全部请求返回 HTTP 402。**

搜索结果只产生候选 URL。任何摘要都不能成为证据；候选页面仍需经过抓取、快照、解析和 EvidenceSpan 定位。

## 方法

- 固定 12 个 G06 查询。
- 对比 GitHub Copilot、Cursor、OpenAI Codex、Claude Code、Gemini Code Assist 的官方来源。
- 主要指标：URL 归一化后的 source-level Recall@10、MRR、成功查询数和单次请求时延。
- 每个金标来源可有多个经验证的官方 URL 别名，URL 迁移不重复计算来源数量。
- 保留每次查询的前十候选 URL，便于回溯评分。

原 v0.1 金标中的 Cursor、Claude Code、Gemini 等官方路径发生迁移。v0.1 没有覆盖；新增 v0.2 清单保存迁移历史。验证过的代表性页面包括：

- <https://cursor.com/pricing>
- <https://help.openai.com/en/articles/11369540-getting-started-with-codex>
- <https://code.claude.com/docs/en/quickstart>
- <https://code.claude.com/docs/en/cli-reference>
- <https://developers.google.com/gemini-code-assist/docs/overview>

## v0.2 结果

| Provider | 成功查询 | Recall@10 | MRR | 平均请求时延 |
|---|---:|---:|---:|---:|
| Exa | 12/12 | 1.0000 | 0.8333 | 606.6 ms |
| SearXNG | 12/12 | 0.9167 | 0.8750 | 3239.5 ms |
| Bocha | 12/12 | 0.0000 | 0.0000 | 126.9 ms |
| Brave | 0/12 | 不可计算 | 不可计算 | 不可计算 |

说明：

- 这是一次冻结清单运行，不是长期 p50/p95 性能测量。
- SearXNG 时延由其上游引擎和网络状态决定，单次平均值波动较大。
- Bocha 返回了候选，但英文官方产品文档没有命中；不能由此推导其中文检索质量。
- Brave 的 HTTP 402 是账户/套餐状态，不计为搜索质量失败。

## 推荐路由

### 英文官方产品文档

并行请求 Exa 和 SearXNG：

- Exa 作为首响应和主排序；
- SearXNG 提供互补候选；
- URL 规范化后合并；
- 相同 source family 只计算一次独立来源；
- 对官方域名和 `source_intent=official` 加权，但仍保留反证搜索。

### 中文查询

Bocha 与 SearXNG 并行，必须另用中文 G01/G06-CN 清单评测后才能决定主次。

### 失败处理

- 429、5xx 和网络断开：有限重试，遵守 `Retry-After`，指数退避并设置总时限。
- 401、402、403：不重试，记录账户或访问状态。
- 所有供应商失败：保留失败事件和查询计划，不能返回伪造的空结论。

## 模型连通性

使用不含敏感信息的最小请求验证 DeepSeek 配置：

- 模型：`deepseek-v4-pro`
- 收到有效响应：是
- 总 token：19

本次仅验证连通性，没有把搜索候选、用户资料或敏感内容发送给模型。

## 后续

1. 建立 G06-CN 中文查询组，评估 Bocha 的正确位置。
2. 运行至少 5 轮，统计 p50/p95 时延、错误率和结果稳定性。
3. 为 Brave 账户启用可用套餐后补测，不复用当前 402 结果。
4. 将 Exa + SearXNG 候选合并器接入实际任务存储和页面抓取器。
