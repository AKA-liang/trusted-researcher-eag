# 报告并发、阶段心跳与多交易所连接器验收记录

日期：2026-07-23

## 结论

本轮关闭了两个明确缺口：报告闭环不再只能逐维度串行等待，长模型调用也不再是完全无状态的黑箱；发行、上市和公告的官方路由从单一上交所扩展到了深交所、北交所、港交所、SEC EDGAR、韩国 KRX KIND 与 DART。

这里的“完成”有严格边界：并发与心跳已经有代码级自动测试；SSE、SZSE、BSE、HKEX、SEC、KRX 和 DART 均已有专用请求/导航逻辑。SZSE、BSE、HKEX、KRX、DART 本轮还分别保存了真实请求链验收结果，不再把入口地址等同于已经取到证据。远端 WAF、robots 和需要 API key 的接口边界仍按真实状态上报。

## 一、报告模型并发

报告闭环现在分成两个有界并发阶段：

1. 按研究维度并发生成候选 Claim；
2. 待生成阶段完成后，对候选 Claim 并发执行证据门禁、修订、反证复核与翻译复核。

并发数由 `ResearchRunSpec.report_max_parallel_dimensions` 控制，默认值为 `3`，允许范围为 `0..8`。设为 `0` 会明确回退到原串行路径，便于排障、复现和低额度运行；大于 `0` 时，实际 worker 数不会超过研究维度数。

并发完成顺序不会改变对外 Claim ID。每个维度预留固定编号区间，区间宽度由 `report_max_claims_per_dimension` 决定，因此即使后一个维度先返回，最终报告仍按计划维度和候选顺序重组。编号中可能出现预留但未使用的空档，这是确定性设计，不是 Claim 丢失。

共享 `TaskStore` 通过进程内可重入锁包装。模型网络等待可以重叠，但 PostgreSQL/MinIO 工件写入仍按临界区串行，从而避免多个线程共用同一连接时破坏任务、工件和模型运行记录。并发不是“所有工作同时写库”。

### 验收点

- 测试提供方记录同时在途调用数，断言 `max_active_calls >= 2`，证明不是只有线程池外壳而模型调用仍串行。
- 两个维度在并发完成顺序不确定时，最终 ID 仍固定为 `F4-A001`、`F4-A004`。
- 最终报告仍需通过原有引用回放、来源质量、反证、翻译和发布门禁；并发没有跳过任何审计阶段。
- 单个维度或 Claim worker 抛出异常时会生成阻塞缺口/拒绝审计并发出失败终态，其他 worker 继续；异常不会被伪装成成功，也不会因为一个 Future 失败而丢掉其他已完成结果。
- 部分恢复最多保留该维度配置上限内的 Claim，汇总前还会再次检查全局 Claim ID 唯一性，防止并发结果互相覆盖。

## 二、阶段事件与模型心跳

所有报告进度都以事件名 `research.report.progress` 写入任务事件流。阶段事件包含单调递增的 `sequence`、`phase` 和报告级 `elapsed_seconds`，并根据阶段附带 `dimension_id`、`claim_id`、`purpose`、`attempt`、token 数或结果计数。生命周期心跳另带 `report_run_id`、`report_elapsed_seconds`、`last_phase` 和 `last_sequence`；单次模型心跳使用独立的 `model_call_elapsed_seconds`，不再覆盖报告总耗时。

当前阶段集合如下：

| phase | 含义 |
|---|---|
| `report_started` | 报告闭环启动，并记录维度数和并发上限 |
| `evidence_packet_ready` | 可回放证据包已建立 |
| `dimension_generation_started` / `dimension_generation_completed` | 单个维度的候选 Claim 生成开始/结束 |
| `model_call_started` | 一次具体模型尝试开始 |
| `model_call_heartbeat` | 模型调用仍在进行，附本次调用耗时 |
| `model_call_completed` / `model_call_failed` | 模型尝试完成/失败；失败事件包含错误码 |
| `claim_audit_started` / `claim_audit_completed` | 单条 Claim 的门禁、修订、反证和翻译链开始/结束 |
| `claim_audit_failed` / `dimension_generation_failed` | 单个并发 worker 异常终止，形成可见阻塞缺口但不吞掉其他结果 |
| `dimension_completed` | 维度审计完成，附接受和拒绝数量 |
| `report_heartbeat` | 整个报告生命周期仍在运行，不局限于模型 HTTP 等待 |
| `report_failed` | 报告闭包以未处理异常终止 |
| `report_completed` | 报告关闭完成，附状态和 Claim 计数 |

心跳间隔由 `ResearchRunSpec.report_progress_heartbeat_seconds` 控制，默认 `15` 秒，正式配置允许 `5..120` 秒。既有每次模型调用的细粒度心跳，也有覆盖证据包构造、排队等待、审计和最终写入的报告生命周期心跳；成功和失败都会在 `finally` 停止后台线程。报告重试命令会把同一事件以 JSON Lines 实时输出到 `stderr`，便于终端、容器日志或上层进度 UI 消费；即使没有传入 UI callback，报告运行内部仍会把事件写入任务事件流。

### 不能夸大的边界

- 心跳证明“当前进程中的模型调用仍在等待”，不等于分布式租约、进程保活或断点续跑。
- SSE 前端断线可依靠事件 ID 重连并续读 TaskStore 中已保存的进度；如果 Python 进程、宿主机或数据库连接直接中断，心跳本身不能恢复计算，仍需使用已保存工件和显式重试入口。
- 当前并发上限不是供应商级 QPS/token bucket。若模型服务限流，现有模型调用错误分类和单次调用重试仍会生效，但运维侧仍需根据实际额度降低并发。
- 本轮没有宣称完成“增量维度缓存”：重复关闭报告可能重新调用模型，而不是自动复用每个已完成维度的最终结果。

## 三、多交易所官方连接器矩阵

统一路由对象现在显式记录 `exchange`、`access_mode` 与 `capability`。控制器只在问题出现上市/发行/披露意图、明确市场提示或已观察到市场标识时注入路由；无关问题不会为了追求数量而注入交易所候选。跨市场任务会拆分主体：例如长鑫科技进入内地市场路由，SK hynix 进入韩国路由，避免把竞争对手名字交叉污染到错误交易所查询中。

### 当前端到端能力

| 市场 | 自动链 | 真实验收 |
|---|---|---|
| SSE | IPO 项目状态 JSON → `auditId` 项目文件；证券代码 → 公司公告 | 延续既有 SSE 专用链和 CDN 节点轮换 |
| SZSE | IPO 项目 GET → 项目详情 GET → 招股/问询/会议/注册材料 PDF；公司公告 JSON POST → 分页 → PDF | “华润”项目查询命中 2 项；详情 `prjid=1003549` 解析 40 份材料；项目 PDF、上市公司公告 PDF 均由 pinned transport 返回 HTTP 200 |
| BSE | 项目 POST → 详情 POST → 递归材料；审核披露/公司公告 POST → 分页 → PDF | `874798` → 项目 `732` → 20 份材料；主控制器取得原始 PDF、解析 14 个可回放块 |
| HKEX | 股份代码/名称 → `stockId` → 分年窗口 → Load More/1000 条上限细分 → 原始 PDF 或旧式 HTML 分卷 | `09880` 解析为 `stockId=1000208870`，取得 2025 年报 PDF（14,922,558 bytes）；腾讯 2005 年旧式入口继续发现 12 个分卷 PDF |
| SEC EDGAR | CIK → submissions JSON；公司 filing Atom；无 CIK 时保留官方全文搜索降级 | CIK 补零、URL 构造和结构化解析有自动测试；本轮没有重复跑 SEC 大文件实时样本 |
| KRX KIND | 六位代码 → 发行人内部标识 → 公告结果 → viewer → `searchContents` → 原始公告 HTML | 项目安全抓取器真实跑通 SK hynix 四跳，最新接收号优先 |
| DART | 无 key 公司公告 GET → 分页 → 英文官方 viewer → 正文分段/附件 viewer → 附件正文 | SK hynix 样本命中 74 条；viewer 127 个正文分段、7 个附件；正文和附件抽样均 HTTP 200 |

### 持久化与主流程接入

- HKEX、SZSE、BSE 的专用连接器不只返回最终 URL：robots 响应、每一页 API 原始响应、详情响应、完整结果摘要和候选注入限制都保存为任务工件。
- 最终公告/PDF 使用 `official_{exchange}_connector` 提供方标识进入统一候选池，之后仍经过普通安全下载、PDF/HTML 解析、定位器回放和证据门禁。
- SZSE/BSE 的搜索 POST 使用新增的受控 `fetch_request`：仅允许 GET/POST、请求体上限 1 MB，继续执行域名白名单、DNS/IP 校验、robots、重定向、总字节数、超时和重试门禁；请求体不会写入网络 trace。
- robots 行为按 RFC 9309 修正：4xx 表示 robots 文件 unavailable，可继续访问；429/5xx 仍按暂时不可达处理。成功取得的 robots 规则仍严格执行。

### 仍需准确上报的边界

- BSE 的 WAF 会拒绝直接固定到公网 Akamai 节点的请求。在本机 VPN/TUN 环境，项目先独立验证 BSE 公网 IP，再启用仅允许 `bse.cn`、阻断其他网络请求且不持久化挑战 Cookie 的系统网络浏览器通道。该通道真实取得项目、详情和原始 PDF；如果 Docker/部署机器没有可用的受信代理/VPN，它会明确失败，不能假设可用。
- DART 无 key 的公开正文链已经打通，韩文 PDF 下载路径被其 robots 明确禁止。OpenDART 公司目录、披露 JSON、原始文档 ZIP、XBRL ZIP 和结构化财务接口现已实现并接入主控制器；真实调用仍需要官方 `crtfc_key`。未配置时系统记录 `credential_required` 并继续公开正文链，不会绕过禁令或假报成功。
- HKEX 普通代理客户端偶发 Akamai 断连，正式连接器必须继续使用项目 pinned client 与已验证节点轮换。
- 远端站点仍可能改版、限流或地区阻断。专用连接器失败会写 `research.official_connector.failed`，不会把入口页、空 JSON 或挑战页当作证据。

## 四、自动测试记录

本轮最终验收执行：

```powershell
python -m pytest -q
```

结果：`399 passed`。

覆盖内容包括：

- 慢模型调用期间产生心跳，事件顺序从 `model_call_started` 到 `model_call_completed`；
- 模型调用之外的整个报告生命周期持续产生 `report_heartbeat`；未知 provider 异常会关闭 model run 并发出失败事件；
- 报告维度确实存在并行在途调用，最终 Claim 排序和 ID 仍确定；
- 中国内地上市问题同时覆盖 SSE、SZSE、BSE，并按证券代码分流；
- SSE 已观察标识解锁项目文件和公司公告接口；
- SZSE GET/POST、分页、项目详情和最终 PDF 候选注入；
- BSE Cookie bootstrap、表单请求、详情递归材料、受限系统 VPN 浏览器降级和最终 PDF 路由；
- SEC CIK 解锁 submissions JSON；
- HKEX code/name → stockId → 完整日期窗口/结果上限处理 → 最终文件；
- KRX lookup 返回标识后解锁完整公告结果查询；
- KRX JavaScript-only viewer、contents bridge 和原始 HTML 链接可转换为可回放 GET，且最新接收号优先；
- DART 无 key 搜索、分页、英文 viewer、正文分段、附件和 robots 禁止路径；
- 跨市场主体不互相污染；
- 无上市/披露意图的问题不注入交易所路由。

这些测试之外，本轮还对 SZSE、BSE、HKEX 和 DART 保存了真实端点结果。它们证明当前链路可用，但不构成远端 SLA 保证。

### 真实闭环复验

对任务 `859c7e0b-8b82-46c1-938c-bb80ba24f04d` 使用真实 `deepseek-v4-pro` 重新关闭报告：

- 证据包：5 个维度、60 个可回放块；
- 真实生成阶段：D01/D02/D03 在同一秒启动并持有三个不同 `model_run_id`，证明模型请求实际重叠；空出的 worker 随即接续 D04/D05；
- 审计阶段同样最多三条 Claim 同时运行；
- 运行期间每 15 秒持续出现报告生命周期心跳和各模型调用心跳；
- 总耗时约 `404.36` 秒（6 分 44 秒），最终状态 `verified`，接受 8 条、拒绝 3 条，阻塞缺口 0；
- 运行时观测文件保存在本地、被 Git 忽略的
  `artifacts/sk-hynix-cxmt-parallel-heartbeat-validation-2026-07-23.json`；可提交的精选最终报告位于
  `evals/research_controller/results/sk-hynix-cxmt-final-report-v0.2.json`；最终报告 JSON 工件 ID：
  `e3434a2d-21d8-4b5b-84ff-de33d4f149b9`。

本次结果证明并发与心跳进入了真实模型/TaskStore 链路，不只是 fake provider 测试。Claim 数量可能因模型生成和门禁结果不同而变化，因此性能对比不能把 Claim 数完全不同的两次运行当作严格基准；404 秒只作为本次真实观测值。

## 五、本轮验收结论

原始两项问题现按以下口径关闭：

1. 报告模型串行且缺少阶段心跳：已解决。真实模型并发、模型心跳、报告生命周期心跳、失败终态和持久事件均已验证。
2. 其他交易所专用连接器尚待扩展：已补齐 SSE、SZSE、BSE、HKEX、SEC、KRX、DART 的专用链，并将 SZSE/BSE/HKEX/DART 从“只有入口”升级为真实请求、深层导航和最终正文/文件链。

关闭不表示所有远端约束消失。BSE 部署环境需要受信系统代理/VPN通道；OpenDART 代码能力已完成，但真实调用需要官方 key，韩文 PDF 受 robots 禁止；进程被杀后的报告断点续跑也不是阶段心跳的能力。以上均作为明确能力边界保留，不再混入“已完成”。
