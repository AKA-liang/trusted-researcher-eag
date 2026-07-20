# F5 任务恢复、统一观测与敏感数据投影实施报告

日期：2026-07-20  
状态：工程与自动验收通过，可进入 F6 同题复测

## 1. 结论

F5 的三个 P0 地基已经形成闭环：

1. 研究流程被定义为九个显式阶段，每一阶段都有数据库检查点、确定性幂等键和可恢复输出。
2. Provider、浏览器、解析器、模型、脱敏器和工作流引擎统一写入 operation 观测记录；模型调用另有模型级输入、治理决定、版本、token 和成本记录。
3. 任务、Artifact、EvidenceSpan、Claim 和 ClaimCandidate 都带敏感级别与访问策略；获准分析读取原文，展示、导出和普通日志只能读取派生投影。

数据库与 MinIO 实跑强制制造了 acquisition、parsing、claim_generation 三处中断。三者都从最近检查点恢复，目标阶段重试两次但只保留一份内容相同的阶段 Artifact。Provider 主源故障时，其已保存的部分结果没有丢失，备用源的实际降级路径可在 operation 记录中查询。

自动验收结果为 7/7，通过后全量单元测试为 119/119。

## 2. 实现内容

### 2.1 数据库

迁移 `008_workflow_observability_redaction.sql` 新增或扩展：

- `workflow_run`：任务、工作流、冻结 spec 哈希、当前阶段和最终状态。
- `workflow_checkpoint`：阶段输入哈希、幂等键、尝试次数、输出 Artifact、指标和错误码。
- `operation_run`：组件、操作、重试链、耗时、错误、输入/输出 Artifact、token、调用量与估算成本。
- `artifact.access_policy`。
- `evidence_span.sensitivity/access_policy`。
- `claim.sensitivity/access_policy`。
- `claim_candidate.sensitivity/access_policy`。
- `redaction_projection` 的规则哈希、源/投影哈希、分规则计数和生成器版本。

任务创建者自动成为 owner，并具有任务内原文分析权限。旧任务数据通过迁移回填，F4 现有候选也完成了兼容性 upsert 验证，仍为 `proposed`。

### 2.2 检查点与幂等恢复

`CheckpointedWorkflow` 固定以下顺序：

1. planning
2. discovery
3. acquisition
4. parsing
5. source_assessment
6. claim_generation
7. counterevidence
8. validation
9. report

每个阶段的输入哈希由冻结 spec、阶段名和先前阶段输出 Artifact ID 生成。恢复时：

- 已完成阶段不执行，只从检查点重建输出。
- 中断阶段增加 attempt_count 后重试。
- “输出已保存、检查点尚未提交”的崩溃窗口依靠任务内内容寻址去重。
- 工作流完成后再次运行，九个阶段全部跳过，不增加阶段 Artifact。
- 输入发生变化时拒绝复用旧检查点，避免把不同任务状态误认为同一次恢复。

### 2.3 统一观测

`operation_run` 覆盖 `provider/browser/parser/model/redaction/workflow` 六类组件。每次操作可以记录：

- 输入和输出 Artifact；
- 状态、错误码、重试来源与尝试次数；
- 耗时、输入/输出数量；
- 输入/输出 token、估算成本和币种；
- 组件版本及其他非敏感元数据。

模型步骤必须同时满足：输入 Artifact 属于本任务、治理决定存在、模型版本存在。模型级 `model_run` 继续保存 provider、model、prompt 模板哈希、敏感数据发送标志、token 和成本。`observability_summary` 会把缺少上述链路的模型调用标为不完整。

本次使用本地确定性模型 fixture，不发生外部调用，估算成本为 0；这验证的是观测和恢复语义，不作为真实模型价格样本。

### 2.4 敏感数据访问与投影

访问语义如下：

| 内容与用途 | 结果 |
| --- | --- |
| public 内容 | 可直接读取 |
| non-public，非任务成员 | 拒绝 |
| non-public，owner/analyst 且 `can_view_raw=true`，用于 analysis | 可读取原文 |
| non-public，用于 display/export/log | 只能读取派生投影 |
| viewer 请求原文分析 | 拒绝 |

投影器目前覆盖邮箱、电话、令牌形态、身份证件形态和显式私有代码标识。投影：

- 只写新 Artifact，不覆盖源 Artifact；
- 保存父子关系、源哈希、投影哈希、规则哈希和每条规则命中数；
- 不把被替换的原始值写入事件或 operation 元数据；
- 对非公开任务的 `task_event` 默认先做日志投影，即使调用方误把上述模式放入 payload，也不以原文落库。

二进制内容当前 fail closed，需要后续增加按文件类型的投影器，不能把无法识别的二进制直接当作“已脱敏”。

## 3. 自动验收

冻结配置：`evals/f5/f5_validation_v0.1.json`  
结果：`evals/f5/results/f5-validation-result-v0.1.json`

### 3.1 中断与恢复

| 中断阶段 | 任务 ID | 目标阶段尝试 | 恢复时跳过阶段 | 恢复后重复 Artifact | 模型调用可追踪 |
| --- | --- | ---: | ---: | ---: | --- |
| acquisition | `45152ea3-dd45-4cd0-863d-79715f692e76` | 2 | 2 | 0 | 是 |
| parsing | `ccabcb93-f918-4b68-9fc2-77af8519a885` | 2 | 3 | 0 | 是 |
| claim_generation | `faf0e0d4-8dd2-4e13-b96d-9fed39bcd893` | 2 | 5 | 0 | 是 |

Claim 中断发生在模型结果已保存、检查点尚未提交之后，因此审计正确保留两次模型调用；两次调用指向同一份去重后的输出 Artifact，没有用覆盖或删除伪造“只调用过一次”。

三个任务都记录了：

- `synthetic-primary` 失败和安全错误码；
- 主源已经保存的部分结果；
- `synthetic-secondary` 成功；
- 检查点的 `degraded` 指标和实际 fallback 选择。

### 3.2 敏感数据

敏感样本任务：`f417d40e-dc80-4f11-afb2-574cb68ca33e`  
源 Artifact：`a3e360c5-b71d-45a5-8612-73356bf6ba4f`

纯合成样本的五类模式各命中一次。display、export、log 三个 audience 均生成了关系完整的投影；授权 analyst 读取到的原文字节与投影前后源 Artifact 哈希一致；viewer 原文分析被拒绝；评测结果文件、事件 payload 和 operation metadata 都没有出现合成原始值。

### 3.3 回归

```text
119 passed in 3.92s
```

另外执行了 F4 ClaimCandidate 兼容性 upsert：新增敏感字段正确继承任务的 `public` 级别，候选仍为 `proposed/passed`，没有改变 revision 证据链。

## 4. 仍然保留的边界

- F5 验收使用完整九阶段的数据库实跑 fixture；F6 必须让真实 Cursor 同题复测通过同一检查点引擎，证明真实 Provider、浏览器和模型接入没有绕开 operation 观测。
- 当前脱敏规则只覆盖冻结的五类 P0 模式；姓名、地址、自由文本实体和图片/PDF 内敏感信息需要类型化策略与误报/漏报评测。
- 权限在应用服务层强制执行。本地开发数据库管理员仍可直接读库；生产化需要数据库账号隔离、密钥管理和对象存储服务端策略。
- F5 只记录成本，不设置硬预算。预算分档应在 F6 得到真实质量、调用量和成本数据后制定。

## 5. F6 入口

F6 使用原 Cursor 问题复测，并把以下输出放在同一任务下：动态页面恢复情况、第三方直接证据、自动 Claim 与修复链、反证覆盖、完整 operation/model 成本摘要，以及供普通查看的脱敏报告投影。只有真实工作流也满足 F5 门禁，才进入受控的三产品 G06。
