# Research Controller 地基实现与真实验证

日期：2026-07-21

## 结论

问题驱动的 Research Controller 第一阶段已实现并通过真实公开网络验证。它现在能把自然语言问题转为研究维度和四类查询，调用真实搜索供应商，保存发现结果，选择和读取正文，生成不可变原始工件与可回放定位器，检查反证/限制/历史路径，按缺口继续下一轮，并在证据仍不足时明确返回 `exhausted`，不会把搜索摘要或未读取链接当成证据。

这仍不是完整研究闭环。当前的 `acquisition_sufficient` 只代表信息获取门禁通过；Claim–Evidence 生成、来源质量/独立性控制、主动反证复核和最终报告尚未接入同一个控制器命令。

## 已实现

- 严格契约：ResearchRunSpec、ResearchPlan、ResearchAction、QueryAttempt、EvidenceSource、ResearchGap、DimensionCoverage、StopDecision。
- DeepSeek 结构化规划：每个维度必须包含 support、counterevidence、limitation、change_history 四类查询。
- 模型审计：规划输入、原始模型输出、仅格式归一化后的版本、最终计划和 model_run 状态全部保留。
- 查询记忆：同一 URL 规范化去重；搜索摘要明确标记为 discovery-only，永不进入证据。
- 搜索供应商瞬时故障重试：传输错误、429 和 5xx 最多进行三次有界尝试；账户/额度类终止错误不重试。
- 候选排序：覆盖缺口优先，标题和摘要仅用于相关性排序；只有正文抓取且定位器回放成功后才占用覆盖槽。
- 正文路由：静态 HTTP、Playwright、PDF/OCR、Hacker News Firebase API；不支持的类型保持显式失败。
- 任务存储：研究规格、查询响应、robots、原始响应、浏览器 DOM、API JSON、规范化 API 文档、解析块、抓取元数据、网络追踪、每轮覆盖和停止决定均保存在任务下。
- 网络安全与恢复：SSRF 公网校验不放宽；VPN fake-IP 使用 DoH 获取并重新校验真实公网地址；HTTP CDN 节点轮换；浏览器使用同一解析器和已校验 IP。
- robots 修复：支持 `*`、`$` 和最长规则；同一站点缓存 robots 文本但针对每个路径重新计算，不复用另一条路径的 allow/deny 结论。
- 地区路径恢复：仅在原路径被禁止时生成同站规范路径，并对新路径重新独立检查 robots；不读取被禁止的原路径。

## 真实验证

最终整合任务：`6adac783-ef1b-4ea8-b848-6527ae77e5b2`

- DeepSeek 模型调用：1 次，审计记录完整。
- Exa 查询：8/8 成功。
- 实际选择并读取来源：6/6。
- 可回放正文块：464。
- D01：6 个来源、464 个块、3 个不同域，无阻塞缺口。
- D02：3 个来源、174 个块；仍缺少正文命中主题关键词和通过 counterevidence 路径读到的相关来源。
- 最终决定：`exhausted`，保留 2 个阻塞缺口；没有生成未经充分证据支持的结论。
- 控制器报告工件：`ca070801-71c2-454b-aeac-65b5226a2eb4`。

专项恢复任务：

- Hacker News API 连接器：任务 `6c972746-b524-4367-b9f2-7f87223660ab`，原始 JSON、规范化 Markdown 和 18 个可回放块成功保存。
- Cursor 地区路径规范化：任务 `6a37f716-6004-4e6e-8554-0c1ea7d7c255`；禁止的地区路径未读取，获准的规范路径产生 42 个可回放块。
- 最终测试：169 项全部通过，`git diff --check` 无补丁空白错误。

## 已知缺口与下一阶段

1. 把现有来源质量分类、复制/转载聚类和独立性图接入候选选择与覆盖门禁，避免仅按域名数量近似质量。
2. 对未覆盖维度自动生成新的 gap-specific 查询，而不仅是继续读取已有候选池。
3. 把现有 Claim 自动化、严格引用门禁、反证计划、修订队列和复核流程接入控制器，形成完整 Claim–Evidence 闭环。
4. 增加 Office、GitHub、RSS、sitemap、通用 API、图像搜索和代表性社区/社交连接器。
5. 增加需要点击、会话、下载和分页的交互式浏览动作；当前 Playwright 仍是有界单页渲染器。
6. 对 Bocha、Brave、SearXNG 继续做真实质量校准；Brave 当前账户月额度耗尽仍应报告为账户状态，而不是配置错误。
