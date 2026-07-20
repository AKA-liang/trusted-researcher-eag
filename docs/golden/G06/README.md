# G06 Golden Run：AI 编程产品团队选型

状态：`PASS / audited-v0.1`

研究截点：2026-07-20（Asia/Shanghai）

## 这次回答什么

本案例面向一个处理私有代码的 20 人软件团队，比较 GitHub Copilot、Cursor、OpenAI Codex、Claude Code 与 Gemini Code Assist 的产品形态、公开基础价格、用量风险、隐私边界和企业控制，并给出按场景选择与 30 天试点方案。

## 核心结论

- 若团队以 GitHub 为主、IDE 混用且希望先降低采购与治理复杂度，GitHub Copilot Business 是最稳妥的默认基线。
- Cursor Teams 更适合愿意统一到 agent-first 编辑器、重视云代理与代码评审整合的团队，但基础费更高，且公开页面没有给出 Standard 两个用量池的精确数值。
- Codex Business 和 Claude Team 的年付标准席位基础费相同。前者适合 Web/CLI/IDE/云端委派和 ChatGPT 工作台合并采购；后者更适合终端优先、跨 IDE 与本地执行工作流。
- Gemini Code Assist Standard 的基础成本与 Copilot Business 同量级，配额最明确；Google Cloud 团队或需要私有仓库定制的团队应分别评估 Standard 与 Enterprise。
- 五款团队/商业方案均给出“不默认用业务内容训练模型”的路径，但保留期、风险分类器、数据处理位置和高级审计能力不同，不能简化为“绝不保留”。
- 公开证据不能证明哪一款在该团队里创造最高 ROI。必须用真实仓库、真实任务和对照指标试点。

## 如何使用

1. 打开 `report.html` 阅读结论、场景建议和证据链。
2. 查看 `product_matrix.json` 获取机器可读产品、价格与隐私口径。
3. 运行 `python price_calculations.py` 复算 20 席 12 个月基础成本。
4. 查看 `claims.jsonl` 与 `conflicts.jsonl` 审计每条结论和冲突裁决。
5. 在采购前重新获取价格页；本报告不是长期不变的报价单。

## 证据边界

- 本轮没有在同一私有代码库上对五款产品做盲测，因此不输出能力总排名。
- Enterprise 定制报价、部分包含用量与模型倍率未公开，保持 `unknown`。
- 社区全网覆盖工具在本环境不可用；仅补充了选定的公开 GitHub Issue 样本，不能推断投诉率。
- 隐私结论用于采购初筛，不替代法务、安全和数据保护影响评估。
- 唯一图表只展示可复算、同单位的基础订阅费，并明确排除用量；异质计费、功能与治理门槛保留为表格。
