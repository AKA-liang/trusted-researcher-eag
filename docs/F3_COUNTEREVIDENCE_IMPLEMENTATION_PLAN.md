# F3 主动反证与研究覆盖实施计划 v0.1

日期：2026-07-20  
状态：公开资料范围内已实施并通过工作流门禁；证据完整性与外部发布门禁未通过  
首个验证题：Cursor Teams 当前价格与私有代码隐私边界  
目标任务：`44a08bf8-f512-4660-bc5c-76f2593612be`

实施结果见 `F3_COUNTEREVIDENCE_IMPLEMENTATION_REPORT.md`。

## 1. 结论先行

F3 不再把“搜到一些负面页面”当作完成反证，而是为每条重要 Claim 保存一套可审计的反证程序：搜索了什么、由哪些 Provider 执行、发现了哪些候选、哪些原文被抓取、哪些证据支持或反对 Claim、哪些材料无法取得，以及最后为什么仍然保留、限定、争议或拒绝该 Claim。

F3 复用现有 `Claim`、`EvidenceSpan`、`claim_evidence` 和 `conflict` 表，不重建证据引擎。新增部分集中在反证查询、执行记录、覆盖矩阵、证据缺口和任务级验收。

首轮仍只研究 Cursor 纵向题，不扩大到完整 G06 五产品横向报告。F3 通过后再进入 F4 的模型候选 Claim 自动化。

## 2. 必须先修复的任务衔接

当前有两个历史任务：

- `f671ca7c-5ca2-47e6-b7bc-2c04d2e320d1` 保存 7 条人工审阅 Claim 和 8 条 EvidenceSpan。
- `44a08bf8-f512-4660-bc5c-76f2593612be` 保存 F1 重跑结果、F2 来源质量、27 条联网核验和当前来源图，但尚无 Claim。

检查结果显示，旧任务的 8 个 `block_id` 在当前任务中匹配为 `0/8`。这意味着 F3 不得复制旧 EvidenceSpan ID，也不得跨任务引用旧证据。

F3.0 必须先完成同任务重新锚定：

1. 把旧任务的 7 条 Claim 只作为人工基准文本和期望标签。
2. 在当前任务的最新原文快照中重新找到对应证据。
3. 重新生成当前任务内的 `EvidenceSpan` 和 locator。
4. 对 7 条 Claim 全量回放；找不到或内容已变化的 Claim 必须更新、降级为 Unknown 或进入缺口，不允许沿用旧结论。
5. 生成旧快照与当前快照的差异报告，特别检查价格、套餐名称、Privacy Mode、模型提供商和留存表述。

F3 的所有后续数据只写入目标任务 `44a…`，从而保证一次任务可以完整运行、恢复、审计和回溯。

## 3. F3 对“反证”的定义

反证不是来源的固定属性，而是证据相对于某条 Claim 的关系。一个来源可能支持 C001，同时限定或反对 C003。

F3 识别四类反证动作：

| 策略 | 目的 | 示例 |
|---|---|---|
| `direct_refutation` | 寻找对同一对象、时间和口径的直接相反事实 | 当前实际价格与 Claim 不同 |
| `scope_limit` | 寻找适用范围、例外、前置条件和定义差异 | Privacy Mode 不等于所有日志零留存 |
| `change_history` | 寻找历史版本、变更公告和时间错配 | 套餐名称或价格已调整 |
| `alternative_explanation` | 寻找能解释同一现象的其他机制 | 临时缓存、滥用调查和模型提供商留存是不同数据路径 |

以下内容不能单独成为反证证据：

- 搜索摘要；
- 未抓取的 URL；
- 没有原文定位器的转述；
- 只表达个人体验的社区帖子；
- 与 Claim 的对象、时间、单位或定义不一致的材料；
- “没有搜到”被直接解释为“Claim 为真”。

受限、付费、需申请或不存在公开文本的材料应记录为 `EvidenceGap`，而不是猜测其内容。

## 4. 首轮研究矩阵

首轮把 7 条人工基准 Claim 映射到 5 个验收维度。查询按维度复用，避免为相互重叠的 Claim 重复发起相同搜索。

| 维度 | Claim | 主要待证问题 | 优先来源 | 可证伪或限定条件 |
|---|---|---|---|---|
| 价格 | C001 | 当前月付、年付、席位和套餐口径 | 当前定价页、官方变更记录、历史快照、采购材料 | 价格变化、税费、套餐更名、月付与年付混写 |
| Privacy Mode 能力 | C002 | Teams 是否包含团队级设置及其适用条件 | 产品文档、管理员文档、变更记录 | 仅部分套餐或模型适用、默认状态不同、功能已变更 |
| 训练与提供商控制 | C003 | “不用于训练”是厂商承诺还是已独立验证 | Data Use、DPA、子处理商与模型提供商政策、独立技术测试、审计材料 | 非 Privacy Mode、第三方模型例外、用途定义差异、只有厂商自述 |
| 留存与缓存 | C004、C005、C007 | ZDR、滥用调查、临时缓存、个人数据和日志是否被错误合并 | Data Use、隐私政策、模型提供商政策、安全分析、事件记录 | 非 ZDR 模型、风险检测、调查留存、缓存不等于所有记录 |
| 审计与合同 | C006 | 只能证明报告可申请，还是能验证控制范围和例外 | Trust Center、SOC 2 报告、DPA、MSA、审计机构材料 | 未取得报告、审计期过期、范围不含相关系统、控制例外未知 |

强制表达规则：

- 官方页面可以直接证明“厂商公开声明了什么”，但不能自动证明技术执行效果。
- F2 中独立性仍为 `unknown` 的第三方页面，在关系未核实前不能计入独立印证。
- 社区、竞争厂商、安全厂商和 SEO 内容可以产生线索；若其引用了上游材料，应追到上游原文。
- 安全、训练、留存和审计结论没有独立证据时，必须显示为“厂商声明”或 Unknown。

## 5. 数据流

```text
旧任务人工基准
  → 当前任务重新锚定与回放
  → material Claim 清单
  → 四类反证查询计划
  → Exa / Brave / Bocha / SearXNG 多路发现
  → F2 来源分类、去重和独立性聚类
  → 按优先级抓取原文
  → ParsedBlock 与可回放 locator
  → supports / refutes / qualifies / context
  → Conflict 与 EvidenceGap
  → Claim 反证状态和研究树覆盖矩阵
  → F3 评分与任务级审计制品
```

F3 不允许搜索 Provider 直接写 Claim，也不允许模型或搜索摘要直接把 Claim 改成 `verified`。

## 6. 新增契约

### 6.1 ClaimResearchTarget

```text
claim_external_id
statement
dimension
materiality                  # material / non_material
verification_level           # vendor_stated / independently_corroborated /
                             # independently_tested / contract_verified /
                             # audit_verified / unknown
expected_source_types[]
counterevidence_status       # not_started / searching /
                             # no_counterevidence_found / conflict_found /
                             # insufficient_evidence
```

`verification_level` 与 Claim 的真假状态分开。比如“Cursor 声称可申请 SOC 2 报告”可以是事实，但 SOC 2 控制执行效果仍为 `unknown`。

### 6.2 CounterevidenceQuery

```text
id
task_id
claim_ids[]
dimension
strategy                     # 四类反证动作之一
text
language
freshness
include_domains[]
exclude_domains[]
spec_hash
```

### 6.3 CounterevidenceAttempt

```text
query_id
provider
started_at
finished_at
status                       # success / empty / failed
request_id
elapsed_ms
candidate_count
unique_domain_count
unique_cluster_count
error_code
estimated_cost
result_artifact_id
```

### 6.4 EvidenceGap

```text
id
claim_ids[]
dimension
gap_type                     # inaccessible / paywalled / requires_request /
                             # not_public / acquisition_failed /
                             # independence_unverified / evidence_absent
description
source_url
access_status
next_action
status                       # open / resolved / accepted_unknown
```

### 6.5 CoverageCell

```text
dimension
claim_ids[]
required_strategies[]
completed_strategies[]
successful_providers[]
eligible_source_clusters[]
supporting_evidence_ids[]
refuting_evidence_ids[]
qualifying_evidence_ids[]
conflict_ids[]
gap_ids[]
status                       # covered / conflict / insufficient / unknown
```

## 7. 持久化设计

新增迁移 `004_counterevidence.sql`，最小包含：

- `counterevidence_query`：任务内去重的逻辑查询；
- `counterevidence_attempt`：每个 Provider 的实际执行结果；
- `claim_research_state`：每条 material Claim 的当前反证状态和验证层级；
- `evidence_gap`：受限材料、失败获取和证据缺口。

已有表继续负责：

- `claim`：Claim 本身；
- `evidence_span`：精确原文与 locator；
- `claim_evidence`：`supports`、`refutes`、`qualifies`、`context`；
- `conflict` 与 `conflict_member`：不能静默合并的冲突；
- `artifact`：查询计划、结果、覆盖矩阵和报告的不可变制品；
- `task_event`：状态变化和审计轨迹。

新增 artifact 类型：

```text
claim_reanchoring_report
counterevidence_plan
counterevidence_search_results
counterevidence_fetch_manifest
counterevidence_review_packet
counterevidence_coverage_report
counterevidence_evaluation
```

关键事件：

```text
claims.reanchored
counterevidence.planned
counterevidence.search_completed
counterevidence.fetch_completed
counterevidence.review_completed
counterevidence.evaluated
```

## 8. 搜索与抓取策略

### 8.1 查询规模

- 5 个维度 × 4 类反证策略，形成最多 20 个逻辑查询。
- 每个逻辑查询首轮尝试 Exa、Brave、Bocha 和本地 SearXNG。
- 记录每个 Provider 的独有域名、独有独立来源簇、延迟和估算成本；F3 首轮以质量为先，完成后再据边际增益制定预算。
- 查询文本和 Provider 返回值均保存到目标任务，搜索摘要始终标记为非证据。

### 8.2 候选优先级

1. 官方上游和一手材料：政策、DPA、子处理商、模型提供商政策、Trust Center、审计材料。
2. 可复现的独立技术研究、安全研究或具名分析。
3. 有明确引用链的可信二手材料。
4. 厂商、竞争者、SEO 和社区线索；只在能提供独特反例或上游链接时抓取。

现有 27 个第三方候选不等于 27 份证据。首轮优先抓取 6 个 `independent_analysis + independence=unknown` 候选并核实其关系，同时追踪全部候选引用的上游原文。厂商、竞争者和社区来源不会被计为独立验证。

### 8.3 停止条件

不能仅按页面数量停止。每个维度满足以下任一条件才停止扩展：

- 已获得可回放的直接反证或重要限定；
- 达到“未发现反证”门禁；
- 明确形成证据缺口，继续搜索需要新的授权材料或外部状态变化；
- 连续第二轮查询不再产生新的合格独立来源簇，并记录饱和判断。

## 9. Claim—Evidence 与冲突规则

1. 关系必须落到 EvidenceSpan，不允许只把整个网页链接到 Claim。
2. `refutes` 要求对象、时间、单位和定义与 Claim 可比较；否则只能是 `qualifies` 或 `context`。
3. 一个 EvidenceSpan 可以关联多条 Claim，但每条关系必须单独说明。
4. 两个可信来源在可比较口径下矛盾时创建 `Conflict`，并保留双方 Claim，不选择性删除。
5. 历史页面与当前页面不一定冲突；若适用时间不同，应记录为变更历史。
6. F3 可以提出 Claim 状态调整建议，但不能未经门禁自动将其改为 `verified`。
7. 第三方复述官方声明不增加独立证据数量；独立性按 F2 的来源簇计算，而不是按 URL 数量计算。

## 10. “未发现反证”门禁

只有同时满足以下条件，Claim 才能标记为 `no_counterevidence_found`：

- 四类策略均有执行记录；
- 所属维度至少两个独立搜索后端成功返回或明确为空；
- 所有高优先级候选均已抓取，或有明确 `EvidenceGap`；
- 去重和上游追踪完成；
- 搜索摘要进入证据的数量为 0；
- 没有未处理的高相关候选；
- 最近一轮没有新增合格独立来源簇。

该状态只表示“在记录的范围和时间内认真搜索但未发现”，不表示 Claim 被证明为真。

## 11. 实施切片

### F3.0：同任务 Claim 重新锚定

- 建立 7 条人工基准清单。
- 在 `44a…` 当前快照重新定位证据。
- 输出内容变化、缺失定位和 Claim 处置报告。
- 7/7 Claim、全部当前 EvidenceSpan 回放通过后才能继续。

### F3.1：契约、数据库和状态机

- 增加 Pydantic 契约与 `004_counterevidence.sql`。
- 扩展 `TaskStore` 的查询、尝试、缺口、冲突和状态方法。
- 确保任务隔离、幂等写入和事件审计。

### F3.2：反证计划器与多 Provider 发现

- 冻结 Cursor 五维、四策略查询清单。
- 调用四个 Provider，保存原始结果和失败。
- 复用 F2 分类、URL 规范化、去重、独立性聚类与上游关系。

### F3.3：优先抓取与证据整理

- 静态优先，证据不可用时升级浏览器抓取。
- 对受限或失败页面创建 EvidenceGap。
- 生成供逐条关系判断的 review packet；摘要不得进入 packet 的证据字段。

### F3.4：关系、冲突和覆盖矩阵

- 把人工或所有者授权的 AI 逐条判断标记为相应 reviewer 类型。
- 写入 supports/refutes/qualifies/context。
- 创建冲突和缺口，计算按独立来源簇的覆盖。
- 不把 AI 复核伪装成人工盲审。

### F3.5：冻结评测与同题回归

- 运行自动门禁和 Cursor 任务级评测。
- 输出 F3 报告、失败原因、未知项和 F4 输入。
- 只有退出条件全部通过才关闭 F3。

## 12. 测试计划

### 单元测试

- 四类查询策略与五维映射；
- 状态枚举和合法转换；
- 查询哈希与幂等去重；
- Provider 成功、空结果和失败记录；
- 搜索摘要禁止进入 EvidenceSpan；
- `refutes` 的对象、时间、单位和定义门禁；
- 独立来源按 cluster 计数；
- EvidenceGap 和停止条件；
- `no_counterevidence_found` 的完整门禁。

### 集成测试

- 7 条 Claim 从当前任务原文重新锚定；
- 任务 A 的 EvidenceSpan 不能链接到任务 B；
- 多 Provider 结果规范化、去重、聚类和优先抓取；
- 抓取失败与付费墙不会被静默删除；
- supports/refutes/qualifies/context 和 Conflict 正确持久化；
- 重跑不产生重复 Claim、EvidenceSpan、查询或关系；
- 所有引用 locator 对不可变原文回放成功。

### 冻结评测

冻结一组已知限定和冲突，例如：

- 年付与月付价格不可混写；
- 套餐包含 Privacy Mode 不等于执行效果已验证；
- “不用于训练”当前只是厂商公开承诺；
- 滥用调查和非 ZDR 模型限定零留存；
- 临时缓存不能代表所有日志和合同记录；
- SOC 2 报告可申请不等于已经审阅控制范围和例外；
- “所有数据绝不留存”是过度概括。

## 13. F3 退出条件

| 门禁 | 目标 |
|---|---:|
| 当前任务 Claim 重新锚定 | 7/7 |
| 跨任务 EvidenceSpan 引用 | 0 |
| 五个维度反证尝试覆盖 | 5/5 |
| 四类策略计划覆盖 | 100% |
| 每个维度成功搜索后端 | ≥2 |
| 搜索摘要作为证据 | 0 |
| 已采用 EvidenceSpan locator 回放率 | 100% |
| 重要已知限定和冲突披露召回率 | 100% |
| 未处理的高相关候选 | 0 |
| 无独立证据的安全结论误标为独立验证 | 0 |
| EvidenceGap 显式记录率 | 100% |
| 任务级制品、事件和结果可回溯 | 100% |

通过后，7 条 Claim 中每一条都必须处于以下明确结果之一：

```text
no_counterevidence_found
conflict_found
insufficient_evidence
```

同时保留其 Claim 状态、验证层级、证据关系、限定条件和时间范围；不能用单一置信度覆盖这些维度。

## 14. 本阶段明确不做

- 不自动生成完整 G06 五产品报告。
- 不让模型自动把候选 Claim 升级为 verified；该能力属于 F4。
- 不把搜索摘要、未抓取页面或社区观点当成高风险事实证据。
- 不在未取得 SOC 2、DPA 或 MSA 时推断其具体内容。
- 不用页面数、Provider 数或调用成本代替证据质量。
- 不为了显示“有反证”而强行把口径不同的材料标成冲突。

## 15. 用户参与

F3 的公开资料搜索、来源筛选、抓取、关系判断和自动测试可以由系统完成，当前不要求用户逐条测试。只有在希望验证非公开 SOC 2、DPA、MSA 或内部采购材料时，才需要任务所有者合法提供并授权相应材料；缺少这些材料时系统保持 Unknown，不阻塞公开资料部分的 F3 验收。
