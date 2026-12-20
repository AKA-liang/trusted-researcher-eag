# 完整研究报告闭环验证（2026-07-21）

## 结论

真实任务 `d320f63b-b918-435d-8ecf-9b8be564a102` 已完成：

- 采集状态：`acquisition_sufficient`
- 报告状态：`verified`
- 可回放来源：4
- 采集阻塞缺口：0
- 通过主张：3
- 拒绝候选：2（保留审计，所属维度已有通过主张，因此不阻塞发布）
- 完整测试：196 passed

最终工件：

- 闭环审计：`cf52ef79-6be9-48b4-81c6-550e351dfa61`
- 最终报告 JSON：`41fccab6-7537-4ada-b934-3532a7132394`
- 最终报告 Markdown：`b4eff1ce-7cf2-41c0-8366-8a635e0cae89`
- 本地复验结果：`output/cursor-privacy-report-closure-v1.2.json`

## 已验证的报告链路

```text
Question
  -> dimension / research_goal / support + counterevidence + limitation + history queries
  -> Bocha + Brave + Exa + SearXNG discovery (snippet 仅作线索)
  -> URL pool / 去重 / 来源角色优先级
  -> HTTP / browser / document full-text acquisition
  -> 原始工件 + ParsedBlock + locator replay
  -> 来源类型 / 直接性 / 独立性 / 冲突风险 / 重复簇
  -> Claim generation
  -> 引文、数字、否定、限定词、主体、来源质量门禁
  -> 同证据修订与重新验证
  -> claim-bound counterevidence review
  -> 目标语言语义等价性复核（最多三轮）
  -> 按维度覆盖的发布门禁
  -> JSON + Markdown + Claim audit + closure artifacts
```

最终通过的三条主张均引用 `cursor.com` 官方 policy 页面，并通过：完整引文一致、locator 回放、来源质量、反证审查和翻译等价性复核。

## 搜索提供商实测

| Provider | 查询成功 | 候选数 | 平均耗时 |
|---|---:|---:|---:|
| Bocha | 8/8 | 40 | 161 ms |
| Brave | 8/8 | 40 | 1,299 ms |
| Exa | 8/8 | 35 | 1,690 ms |
| SearXNG | 8/8 HTTP 成功 | 0 | 3,081 ms |

Brave 新 key 已确认可用，不再是 HTTP 402。SearXNG 本轮虽然调用成功但返回零候选，不能计为有效检索能力，仍需单独诊断引擎、语言和限流配置。

## DeepSeek v4 Pro 高思考实测

配置：`deepseek-v4-pro`、`thinking.type=enabled`、`reasoning_effort=high`。真实 API 冒烟测试返回模型名与配置一致。

最终一次报告复验（不重复搜索和抓取）：

| 阶段 | 调用数 | 输入 tokens | 输出 tokens | 总 tokens | 累计模型延迟 |
|---|---:|---:|---:|---:|---:|
| Claim generation | 3 | 10,559 | 14,797 | 25,356 | 191.7 s |
| Grounding repair | 7 | 5,008 | 20,423 | 25,431 | 290.0 s |
| Counter review | 4 | 7,716 | 8,923 | 16,639 | 130.5 s |
| Translation fidelity | 5 | 1,966 | 5,314 | 7,280 | 83.7 s |
| 合计 | 19 | 25,249 | 49,457 | 74,706 | 695.9 s |

墙钟时间约 718 秒。质量门禁通过，但延迟和输出 token 很高；下一阶段应在保持门禁的前提下增加阶段缓存、断点复用、小模型预规范化与预算路由。

## 两个开源项目的吸收情况

已吸收并实现：

- `dzhng/deep-research`：research goal、广度/深度发散、并发查询、根据新发现继续追问。
- `jina-ai/node-DeepResearch`：search/visit/reflect/answer 控制思想、gap queue、query memory、URL pool、去重、主机多样性、失败后重规划、调用与 token 追踪。

在此基础上增加了两个参考项目没有完整提供的能力：不可变原始工件、稳定 locator、引用回放、来源质量/独立性、Claim–Evidence 硬门禁、反证修订、跨语言等价性门禁、任务级完整审计。不是 fork 或逐行复刻，而是吸收方法后按本项目的可信要求重建。

## 尚未复刻的“全套网页搜索工具”能力

当前不能声称已经完整复刻：

- 图片搜索和多媒体检索
- finance / weather / sports / time 等专用垂直数据接口
- 通用 GitHub、RSS、sitemap、任意 API 专用连接器
- 代表性的社区/社交平台采样
- 登录态、交互点击、表单和复杂会话浏览
- 完整 Office 文档提取器
- SearXNG 稳定有效召回

当前已具备的是可信研究地基和可验证报告闭环，不是与外部网页检索工具的全能力平齐。

## 下一步

1. 报告阶段增加 checkpoint：复验时只重跑失败阶段，不重新生成已通过主张。
2. 诊断 SearXNG 零召回，并把“HTTP 成功”和“有效候选”分开监控。
3. 增加 GitHub、RSS、sitemap、通用 JSON API 与 Office 专用连接器。
4. 增加图片/多媒体与社区采样通道。
5. 用 G01、G06、G08 跑同一套 verified-report 指标，比较质量、耗时、token 和失败分布。
