# Deep Research 开源项目参考评审

评审日期：2026-07-20  
评审对象：`dzhng/deep-research`、`jina-ai/node-DeepResearch`

## 结论

两个项目都有参考价值，但都不适合直接作为本项目的数据与证据底座。

| 项目 | 参考价值 | 适合借鉴 | 不应照搬 |
|---|---|---|---|
| [dzhng/deep-research](https://github.com/dzhng/deep-research) | 中等，适合作为最小研究循环基线 | `researchGoal`、宽度/深度递归、逐层收窄宽度、并发查询、根据新发现生成追问 | 把压缩后的 learnings 当研究资产、只附平面 URL 列表、分支失败后返回空结果、忽略来源权威性的提示词 |
| [jina-ai/node-DeepResearch](https://github.com/jina-ai/node-DeepResearch) | 高，适合作为研究控制器的重要参考 | search/visit/reflect/answer 状态机、缺口队列、查询记忆与去重、候选 URL 池、主机多样性、搜索后禁止立即回答、失败评估后的重规划、调用和 token 追踪 | 搜索 snippet 进入知识层、首步直接回答绕过评估、以 LLM 自评替代证据门禁、额度耗尽后的“必须给答案”策略 |

建议：不 fork 两个项目；在现有 EAG、任务存储、证据定位器和 Claim—Evidence 模型之上，自行实现 Research Controller。

## 可验证的设计观察

### dzhng/deep-research

项目明确以少于 500 行的易读实现为目标，主流程是生成 SERP 查询、处理结果、生成 follow-up，再按 breadth/depth 递归。`deep-research.ts` 会把前一层 `researchGoal` 和新追问组合成下一层查询，并在递归时降低 breadth。

这套设计的价值是简单、容易验证，适合成为我们 Research Controller 的最小行为基线。它不适合作为证据底座：最终产物主要是模型压缩的 learnings 和 visited URL，缺少原文制品、稳定 locator、来源独立性、冲突和 Claim 级引用关系。其系统提示还写有“source is irrelevant”并允许推测；这与本项目的来源质量和 fail-closed 原则冲突。

### jina-ai/node-DeepResearch

该项目实现了更完整的控制循环：维护 `gaps`、已搜索查询、候选 URL、已访问 URL 和失败 URL；动态选择 search、visit、reflect、answer 等动作；对查询去重；按相关性重排 URL；每个 hostname 保留有限候选以增加来源多样性。

最值得吸收的约束是：search 完成后立即禁用 answer，要求后续 visit/read，避免把搜索摘要直接当答案。它还会把失败评估转成 improvement plan，并通过 reflect 生成新的 gap questions。

它仍不满足本项目的可信要求：搜索摘要会进入 loose knowledge，答案评估主要依赖模型自评，首步答案可能跳过评估，停止条件主要是 token budget；最终也没有不可变原始制品和 locator 回放门禁。

## 适合我们的 Research Controller

```text
ResearchSpec
  -> Coverage/Gaps 初始化
  -> 生成带 research_goal 的查询批次
  -> 多 Provider 搜索（结果仅为候选线索）
  -> 查询去重 + URL 规范化 + 来源多样性排序
  -> 强制 Fetch/Browser/Document Read
  -> 保存原始制品 + 解析块 + locator
  -> 来源质量、独立性和时效评估
  -> Claim—Evidence / Counterevidence 门禁
  -> 更新 Coverage/Gaps
  -> 按边际信息增益、质量门槛和预算决定继续或停止
```

### 直接吸收

1. 每条查询必须携带 `research_goal` 和目标 coverage dimension。
2. 维护任务级 gap queue、query memory、URL pool、visited/bad URL 集合。
3. 查询规范化和语义去重，避免换词后重复消耗 Provider。
4. 候选排序同时考虑相关性、来源类型和 hostname/source-family 多样性。
5. 搜索步骤之后禁止生成事实结论；只有获取原文并形成可回放 EvidenceSpan 后才允许提出 Claim。
6. 失败评估必须产生结构化 gap 或新的获取动作，而不是只重写答案。
7. 为每次 action 保存输入、输出、耗时、Provider、错误分类、成本和父动作。

### 保留并强化本项目已有能力

1. 原始响应、HTML/PDF、解析块、截图和 hash 按任务不可变保存。
2. 搜索 snippet 永远只属于 discovery，不进入 EvidenceSpan。
3. locator 回放、精确引文、来源独立性和反证是确定性门禁。
4. 允许最终状态为 `unknown`、`blocked_by_source` 或 `insufficient_evidence`。
5. 停止条件不只看 token：还要看 coverage、独立证据数量、反证状态、查询边际增益和 Provider 健康度。

## 下一阶段实现顺序

1. 定义 `ResearchRun`、`ResearchAction`、`ResearchGap`、`QueryAttempt` 和 `StopDecision` 契约。
2. 实现确定性状态机和任务级幂等持久化；模型只提出候选动作，程序决定动作是否合法。
3. 接入现有 Provider、HTTP、Browser 和 PDF 路由，禁止 Controller 绕过采集网关。
4. 增加 search 后不能 answer、snippet 不能成为 evidence、失败必须留下 gap 的门禁测试。
5. 用 G01、G06、G08 各跑一次完整循环，比较覆盖、深度、独立证据、失败分布、耗时和成本。

