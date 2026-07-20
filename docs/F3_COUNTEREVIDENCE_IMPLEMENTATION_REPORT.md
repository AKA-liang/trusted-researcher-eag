# F3 主动反证与研究覆盖实施报告 v0.1

日期：2026-07-20  
目标任务：`44a08bf8-f512-4660-bc5c-76f2593612be`  
状态：公开资料范围内的 F3 工作流已完成；证据并未全部闭合，尚不可标记为外部发布就绪。

## 结论

F3 已经把“搜索负面材料”升级成 Claim 绑定、可恢复、可回放、可审计的反证程序。五个研究维度都执行了直接反驳、范围限定、变更历史和替代解释四类查询；Provider 失败、候选摘要、原文抓取、证据关系、冲突和资料缺口均保存在同一任务下。

冻结评测结果为：

- F3 工作流门禁：通过；
- 研究过程覆盖：5/5 维度完成；
- 证据完整：否；
- 外部发布就绪：否；
- 需要补证的原始 Claim：C003、C005、C006；
- AI 审阅明确标记为非人工审阅。

这两个“不通过”是预期的诚实结果：它们阻止系统把厂商承诺、无法取得的 SOC 2 报告或未执行的技术测试误写成独立验证事实。

## 实施内容

### 同任务重新锚定

旧任务的 7 条 Claim 和 8 个证据引用已在当前任务的不可变原文快照中重新定位：

- 7/7 Claim 写入当前任务；
- 8/8 唯一证据引用精确匹配；
- 8/8 locator 从原始 artifact 回放成功；
- 0 条采用模糊匹配；
- 0 条跨任务复用 EvidenceSpan ID。

结果见 `evals/counterevidence/results/cursor-f3-claim-reanchoring-v0.1.json`。

### 反证计划与执行

- 5 个维度：价格、Privacy Mode、训练、留存、审计；
- 4 类策略：直接反驳、范围限定、变更历史、替代解释；
- 20 个冻结逻辑查询；
- 4 个检索 Provider；
- 80 次实际 Provider 尝试；
- 59 次成功或空结果，21 次失败；
- 824 条原始候选，所有候选摘要均标记为非证据；
- 每个维度至少有 Exa、Bocha、SearXNG 三个成功 Provider，超过冻结门槛 2。

Brave 本轮 20/20 失败，但失败被完整记录，没有被成功结果掩盖，也没有阻止其他三路完成覆盖。

### 获取与证据审阅

F3 最终任务内共有 47 个成功抓取页面记录。定向一手资料包括 Cursor 当前隐私治理、Data Use、隐私政策、安全页、DPA、代码索引工程说明、定价/团队页、Anthropic ZDR 范围说明和 NVD 漏洞记录。

AI 在任务所有者授权下完成内部审阅：

- 7 条原始 Claim 全部给出反证状态；
- 新增 2 条互相冲突的索引存储位置 Claim；
- 19 个采用的证据块全部从不可变原文回放成功；
- 1 个冲突被显式登记，并只在“公开文档表述”层面解决；
- 5 个研究性缺口被显式登记；
- 另外保留 17 个抓取失败缺口，共 22 个开放缺口。

### 冲突处理

第三方 Kognita 页面声称向量索引和 embeddings 保存在本机；Cursor 当前 Data Use 明确说 embeddings、哈希和文件名等元数据可能存入数据库，Cursor 工程文章也说明新代码库索引会上传文件。任务把两种表述分别保存为 C008 和 C009，并登记冲突。

公开文档层面的处理结果是采用当前 Cursor 说明，拒绝把 Kognita 的说法当作当前事实；但没有把这一结果提升为“独立实测”，因为尚未进行授权网络与存储复现。

## Claim 结果

| Claim | 反证状态 | 验证层级 | 当前判断 |
|---|---|---|---|
| C001 价格 | `no_counterevidence_found` | `vendor_stated` | 未发现可采的当前价格反证；保留税、定制价格和未来变更限定 |
| C002 Teams Privacy Mode | `no_counterevidence_found` | `vendor_stated` | 功能和管理员强制能力仍成立；不等于所有数据均不存储 |
| C003 不训练及提供商控制 | `insufficient_evidence` | `vendor_stated` | 当前厂商承诺仍在，但缺合同和独立执行验证 |
| C004 ZDR 边界 | `no_counterevidence_found` | `vendor_stated` | 发现更多边界：非 ZDR 模型、分类器、Cloud Agents 和个人数据留存 |
| C005 临时文件缓存 | `insufficient_evidence` | `vendor_stated` | 文档支持，但密钥生命周期和实际存储行为未独立测试 |
| C006 SOC 2 报告可申请 | `insufficient_evidence` | `vendor_stated` | 只验证“可申请”声明，未取得报告正文 |
| C007 不能推出绝对零留存 | `no_counterevidence_found` | `unknown` | 当前公开资料进一步支持该否定性结论 |

`no_counterevidence_found` 只表示冻结反证程序达到门禁且未找到可采反证，不表示 Claim 已被独立证明。

## 关键新发现

1. Cursor 当前隐私治理文档明确说 Cloud Agents 是唯一需要 Cursor 存储代码的功能；因此 Privacy Mode 不能被概括成“所有功能都零存储”。
2. 少数模型可能要求提供商留存，并需要管理员审批；这限定了笼统的 ZDR 表述。
3. Anthropic 的上游 ZDR 说明要求按组织批准，并保留安全分类器结果；这支持把提供商协议与具体组织、模型和安全例外绑定。
4. Cursor 当前 Data Use 说明索引会上传代码块，embeddings 和元数据可能存入数据库；文件请求缓存、索引缓存和 Cloud Agent 仓库必须拆开描述。
5. NVD 的 CVE-2025-61591 说明历史版本在特定 MCP OAuth 场景存在命令注入/RCE 风险；SOC 2 可申请不能被推导成产品无漏洞。

## 仍需用户或采购侧提供的材料

公开资料部分不需要用户逐项测试。若要把 C003、C005、C006 提升到更高验证层级，需要：

- Cursor 与适用模型提供商的 ZDR 合同或工作区适用清单；
- SOC 2 Type II 报告正文，以及范围、期间、例外和 CUECs；
- Cloud Agent 仓库、VM、备份和日志的分项删除 SLA；
- 对文件缓存密钥生命周期、索引上传和删除行为的授权复现实验。

## 冻结评测与测试

- 自动测试：95/95 通过；
- 重新锚定率：100%；
- 采用证据回放率：100%；
- 搜索摘要进入 EvidenceSpan：0；
- 五维四策略覆盖：5/5；
- `no_counterevidence_found` 声明门禁：4/4 通过；
- 外部发布门禁：未通过，原因是仍有证据不足 Claim、开放缺口且没有人工审阅。

主要制品：

- 计划：`evals/counterevidence/cursor_f3_plan_v0.1.json`
- 搜索摘要：`evals/counterevidence/results/cursor-f3-search-summary-v0.1.json`
- 审阅结果：`evals/counterevidence/results/cursor-f3-review-result-v0.1.json`
- 覆盖评分：`evals/counterevidence/results/cursor-f3-coverage-score-v0.1.json`
- 最终来源图：`evals/counterevidence/results/cursor-f3-source-quality-final-v0.1.json`

## F4 输入

F3 可以进入 F4。F4 应复用本轮的 Claim 状态机、EvidenceSpan 回放、冲突和缺口机制，把模型生成的候选 Claim 限制在 `proposed`，只有通过引用、反证和验证层级门禁后才允许升级。

