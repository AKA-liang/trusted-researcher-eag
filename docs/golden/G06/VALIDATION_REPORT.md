# G06 验证报告

验证日期：2026-07-20  
研究截点：2026-07-20（Asia/Shanghai）  
结果：`PASS / audited-v0.1`

## 1. 交付结论

G06 已从信息发现供应商 bake-off 与任务测试方案升级为可回归的产品选型 Golden Run。它回答一个处理私有代码的 20 人团队如何在未来 12 个月筛选 GitHub Copilot、Cursor、OpenAI Codex、Claude Code 与 Gemini Code Assist，并给出分场景建议和 30 天试点，而不是输出一个脱离场景的总冠军。

默认假设下的采购基线是 GitHub Copilot Business；该结论依赖 GitHub 托管、IDE 混用和治理优先条件。Cursor、Codex、Claude 与 Gemini 分别在编辑器统一、云端委派、终端优先和 Google Cloud 场景成为更合适候选。

## 2. 数据与证据覆盖

- 5 个固定比较产品。
- 21 个登记来源：16 个官方产品/价格/隐私/配额来源、3 个独立研究来源、2 个选定公开用户报告。
- 14 条 Claim，覆盖价格、用量、隐私、产品范围、独立生产力证据与条件式建议。
- 7 条 Conflict，覆盖价格承诺期、停止销售方案、产品迁移、生产力证据、ZDR例外和用户报告反例。

## 3. 机器复算与结构校验

`python price_calculations.py` 使用 Decimal 复算并断言：

- Copilot Business：4,560 美元。
- Cursor Teams Standard：7,680 美元。
- ChatGPT Business + Codex：4,800 美元。
- Claude Team Standard：4,800 美元。
- Gemini Code Assist Standard：4,560 美元。

`python validate_g06.py` 校验：

- 三个 JSON 与两个 JSONL 文件可解析。
- 产品集合固定为 5 个，来源 ID 唯一且所有 Claim/Conflict 引用可解析。
- 结构化矩阵、报告数据与价格脚本结果一致。
- 报告包含必需章节、1 张图、8 张表、4 个指标卡和可交付 HTML。

## 4. 人工证据审计

通过：

- 产品与底层模型分开比较。
- 年付与月付、基础费与用量费分开。
- 最新公告覆盖旧公告，同时保留老客户过渡边界。
- 不训练、保留期、ZDR例外、遥测和本地缓存分别描述。
- 厂商功能声明、独立研究、用户报告和分析建议分别标记。
- METR 早期 RCT 没有被外推为当前五产品排名；元分析也没有被写成确定性 ROI。
- 公开 GitHub Issue 同时保留反例，未用于估计发生率。

保留限制：

- 没有同仓库五产品盲测。
- Enterprise 定制报价与若干包含用量未知。
- 代表性社区采样未完成。
- 中国网络、完整法律条款、数据驻留适配和迁移成本未验证。

## 5. 图表与报告交付验证

唯一图表是同口径的 20 席 12 个月基础订阅费水平条形图，使用从零起始的绝对金额，并明确排除税、API、credits、第三方模型和超额使用。它不表示总拥有成本或产品价值排名。

`report.html` 交付结果：

- validation：passed
- package：passed
- verification：passed
- 内容：26 blocks、1 chart、8 tables、4 metric cards
- 视口：1440px 与 390px 通过
- 来源弹窗：通过
- 键盘来源交互：通过

## 6. 项目回归

项目测试：`93 tests passed`。

## 7. 使用边界

本 Golden Run 适合回归产品分类、最新价格、条件式隐私、用量透明度、冲突裁决、场景推荐和试点设计。它不是法务结论、安全认证、厂商合同报价或确定性生产力预测。
