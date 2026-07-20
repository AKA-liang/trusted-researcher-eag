# F4.1 Claim 版本化修复闭环实施报告

日期：2026-07-20  
任务 ID：`44a08bf8-f512-4660-bc5c-76f2593612be`

## 1. 结论

F4.1 已完成。系统现在不仅能发现并拦截 Claim 问题，还能通过显式 repair spec 创建不可变修订、保存字段 diff、重新运行全部门禁，并在不修改证据和 `proposed` 状态的前提下更新当前候选投影。

F4-A007 已完成真实修复：revision 1 保留原模型表述及 `negation_grounded`、`qualifiers_grounded` 两个失败原因；revision 2 删除无依据的 `unless overridden` 和 `without admin opt-in`，改为原文支持的“非 ZDR 模型会被标识，或需要管理员选择启用”。revision 2 全部门禁通过，证据 block、完整引文和关系均未改变，候选状态仍为 `proposed`。

修复后的冻结评测为 7/7 基准 Claim 召回（100%）；引用覆盖、locator 回放、数值完整、状态约束仍为 100%，可发布的无依据 Claim 为 0。

## 2. 数据模型

新增三个追加式历史表：

- `claim_candidate_revision`：不可变候选内容版本、父版本、内容哈希、来源、操作者和修订理由。
- `claim_candidate_validation_run`：每个 revision 的门禁版本、完整结果与验证哈希。
- `claim_repair_attempt`：repair spec、前后 revision、失败原因、建议字段、字段 diff、结果和理由。

三个表都禁止 `UPDATE` 和 `DELETE`。`claim_candidate` 继续作为当前投影，通过 `current_revision_id` 指向权威版本；历史不依赖该投影。

## 3. 修复约束

- repair spec 必须声明目标候选、预期父版本、预期失败原因、操作者、方法、理由和字段变更。
- 禁止变更 `external_id`、`status`、`model_confidence` 和 `evidence`。
- 允许修改声明、原语言声明、Claim 类型、主体、时间、数字、单位、计费口径、限定条件和重要性。
- 每次修订重新执行全部门禁，不只重跑原失败门禁。
- 修订未通过时仍保留 revision 和失败结果，候选不能离开修复队列。
- 通过只改变 `gate_status`；`status` 仍为 `proposed`，等待人工或后续审阅。
- repair spec 具有任务级幂等键；重复执行不会创建重复修复记录。

## 4. F4-A007 实跑结果

| 项目 | Revision 1 | Revision 2 |
|---|---|---|
| 来源 | 原始模型输出 | 用户同意的 AI 修订建议 |
| 门禁状态 | repair | passed |
| 失败原因 | negation、qualifier 未落地 | 无 |
| 证据 | 原 block 与完整引文 | 完全相同 |
| 候选状态 | proposed | proposed |

数据库审计结果：10 个候选全部具有当前 revision；共有 11 个 revision、11 个去重验证运行、1 个修复尝试。直接修改 revision 的测试被数据库触发器拒绝。

## 5. 交付物

- `infra/postgres/init/007_claim_candidate_revisions.sql`
- `src/trusted_researcher/claim_automation/repairer.py`
- `evals/claim_automation/cursor_f4_a007_repair_v0.1.json`
- `evals/claim_automation/cursor-f4-post-repair-result-v0.1.json`
- `evals/claim_automation/cursor-f4-post-repair-evaluation-v0.1.json`
- `evals/claim_automation/cursor-f4-post-repair-blind-review-v0.1.json`
- `evals/claim_automation/cursor-f4-post-repair-ai-blind-review-v0.1.json`

人工盲审仍未完成，AI 二次审阅不会被标记为人工结果。F4/F4.1 工程闭环已完成，下一步可进入 F5。

