# F4 受治理 Claim 自动化实施报告

日期：2026-07-20  
任务：Cursor Teams / Privacy Mode 纵向验证  
任务 ID：`44a08bf8-f512-4660-bc5c-76f2593612be`

## 1. 最终结论

F4 的工程实现和自动质量门禁已通过。DeepSeek 只提出 `proposed` 候选，确定性程序负责逐字引文、块 ID、artifact locator 回放、数字、否定词、限定条件、主体和 Claim—Evidence 关系检查。模型没有把任何候选升级为 `verified`，F4 候选也没有写入正式 Claim 表。

原始生成结果为 10 条候选：9 条通过，1 条进入修复队列，0 条硬拒绝。对 7 条 Cursor 人工基准 Claim 的自动召回为 6/7（85.7%），达到 85% 门槛；关键 Claim 引用覆盖、证据回放、数值字段完整和 `proposed` 状态约束均为 100%，无依据 Claim 进入可发布结果为 0。随后 F4.1 使用显式、版本化 repair spec 修复 F4-A007，修复后 10 条全部通过、基准召回为 7/7；原始输出、失败原因、字段 diff、修订版本和重新验证结果全部保留，详见 `F4_1_CLAIM_REPAIR_IMPLEMENTATION_REPORT.md`。

## 2. 架构与治理

- 统一 `LLMProvider` 和 DeepSeek OpenAI-compatible 适配器；错误中不包含密钥。
- 每次调用保存最小输入 artifact、提示模板哈希、模型版本、策略决定、原始结构化输出、耗时、Token、失败原因和请求 ID。
- 按任务保存 `claim_candidate` 与 `claim_candidate_evidence`；候选状态只能是 `proposed`。
- 证据必须引用完整正文块，不能缩写、改写或引用搜索摘要。
- 支持 `supports`、`refutes`、`qualifies` 和 `context` 关系。
- 结构格式只允许机械归一化，例如字符串列表和枚举别名；不得修改声明、数字、块 ID 或引文。
- 支持离线重新运行确定性门禁，不需要再次调用模型。
- 冻结 DeepSeek 价格快照；后续调用记录缓存命中/未命中 Token、币种、成本和估算依据。

## 3. 结构化输出可靠性

最初把 9—10 条长引文 Claim 放入单一响应。4 次单批实验均未形成可用候选：主要失败是输出达到上限后 JSON 截断，另有一次完整 JSON 使用非契约枚举。没有降低证据门禁，而是改为三个有边界的生成批次：

1. 价格与 Privacy Mode：3 条。
2. 训练与留存边界：4 条。
3. 审计与索引存储：2—3 条。

每批独立保存输入、输出、模型运行和重试。最终三个批次生成 10 条候选；第三批第一次仍截断，只重试该批后成功。一次误启动的重复进程已停止，其未完成运行被标记为 `cancelled_duplicate_process`，没有悬挂运行或候选污染。

## 4. 严格门禁发现的问题

初始门禁只要求声明中出现某个否定词，未要求 `unless`、`without` 等具体例外词也在证据中出现。AI 二次盲审发现 F4-A007 添加了 `unless overridden` 和 `without admin opt-in`，而原文只说非 ZDR 模型会被标识，或需要管理员选择启用。

门禁随后升级为：

- 否定/例外词必须逐词受证据支持。
- 每条 qualifier 必须达到词汇落地率，并单独通过否定词检查。
- 主体允许可解释的英语词形变化，但至少 60% 的实词必须落在声明、证据或来源 URL 中。

升级后 F4-A007 进入修复队列。系统保留 85.7% 基准召回，没有为了得到 100% 而放宽规则。

## 5. 冻结评测

| 指标 | 门槛 | 结果 | 状态 |
|---|---:|---:|---|
| 7 条人工基准 material Claim 召回 | ≥ 85% | 6/7，85.7% | 通过 |
| 关键 Claim 引用覆盖率 | 100% | 100% | 通过 |
| Evidence locator 回放率 | 100% | 100% | 通过 |
| 数值 Claim 对象、时间、单位、计费口径完整率 | 100% | 100% | 通过 |
| 候选保持 proposed | 100% | 100% | 通过 |
| 无依据 Claim 进入可发布结果 | 0 | 0 | 通过 |
| 通过门禁的候选进入盲审包 | 100% | 9/9 | 通过 |

缺失的人工基准是 C004 的完整“滥用检测与非 ZDR 边界”原子 Claim。相关证据已经取得，但模型候选含额外、错误限定，因此没有计为召回。C007 的“不能宣称所有数据绝不留存”仍由索引存储候选支持。

## 6. 二次审阅

在隐藏模型置信度的情况下，对 9 条通过门禁的候选进行了 AI 二次审阅：9/9 标记为 `supported`。F4-A010 与 F4-A005 实质重复，应在报告阶段聚类。该结果明确标记为 `ai_secondary_review`，不冒充人工盲审；用户人工盲审尚未完成。

## 7. 时间与成本

当前 DeepSeek-V4-Pro 冻结价格为：输入缓存命中 0.025 元/百万 Token、输入缓存未命中 3 元/百万 Token、输出 6 元/百万 Token。历史调用尚未保存缓存拆分，以下按“所有输入均未命中”计算保守上界：

- 形成最终结果的实际工作流（含第三批一次失败重试）：输入 6,555、输出 19,833 Token，成本上界约 0.138663 元。
- 形成最终被接受的三个输出：输入 5,019、输出 14,833 Token，成本上界约 0.104055 元。
- F4 全部开发实验（含单批失败、分批实验和误启动重复进程）：输入 18,747、输出 58,308 Token，成本上界约 0.406089 元。
- 最终成功命令墙钟时间约 253 秒；三个被接受模型响应的累计延迟约 188 秒。

价格来源：`https://api-docs.deepseek.com/zh-cn/quick_start/pricing`，快照日期 2026-07-20。后续模型运行会直接记录缓存拆分和准确估算依据。

## 8. 交付物与下一步

主要交付物：

- `src/trusted_researcher/llm/`
- `src/trusted_researcher/claim_automation/`
- `infra/postgres/init/005_claim_automation.sql`
- `infra/postgres/init/006_model_usage_cost.sql`
- `evals/claim_automation/cursor_f4_generation_v0.1.json`
- `evals/claim_automation/cursor_f4_golden_v0.1.json`
- `evals/claim_automation/cursor-f4-generation-result-v0.1.json`
- `evals/claim_automation/cursor-f4-evaluation-result-v0.1.json`
- `evals/claim_automation/cursor-f4-blind-review-v0.1.json`
- `evals/claim_automation/cursor-f4-ai-blind-review-v0.1.json`

自动回归全部通过。F4/F4.1 的工程与自动验收关闭；人工盲审保留为用户质量判断节点。下一步进入 F5：显式检查点恢复、模型/Provider 成本观测汇总、任务级敏感原文与展示脱敏投影。
