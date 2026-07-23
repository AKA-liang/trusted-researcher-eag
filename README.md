# Trusted Researcher EAG

Trusted Researcher 的证据获取与研究控制层（Evidence Acquisition Gateway）。项目面向可追溯、可质疑、可持续更新的研究工作流，把自然语言问题转成研究计划，获取并保存可回放证据，持续检查覆盖缺口，最终为 Claim–Evidence 分析与报告交付提供审计基础。

## 核心能力

- 将问题拆解为研究维度、支持证据、反方证据、限制和变化历史查询
- 通过可替换的数据提供方获取静态网页、动态页面、PDF、Office 文档和图像
- 支持 GitHub、Hacker News、社交平台及财经、天气、体育、本地信息等专用连接器
- 规范化、去重并保存不可变原始工件、证据块、定位器及来源元数据
- 评估来源质量，识别来源关系与证据冲突
- 自动生成、重锚定和复核可追溯的研究主张
- 通过动态停止门禁显式暴露覆盖缺口，避免把搜索摘要或未读取链接当作证据
- 记录模型用量、成本和研究过程中的治理信息
- 提供“信号棱镜”Web 界面，以零网络演示或显式配置的快照/SSE 模式展示研究进度

## 技术栈

- Python 3.12+
- PostgreSQL
- MinIO
- SearXNG
- Docker Compose
- React、Vite、GSAP

## 本地开发

创建本地环境文件并按需填写服务密码和数据提供方密钥：

```powershell
Copy-Item .env.example .env
```

安装完整开发依赖并运行测试：

```powershell
python -m pip install -e ".[dev,pdf]"
python -m pytest
```

运行研究控制器或关闭报告：

```powershell
eag-research-intake --question "一个未经扩写的真实问题" --as-of 2026-07-22
eag-research-run --question "一个未经扩写的真实问题" --as-of 2026-07-22
# 用户编辑并确认 intake 输出的 scope_card 后：
eag-research-run --scope-card research-scope-card.json
eag-research-run --help
eag-report-close --help
```

`eag-research-intake` 会先生成并按任务保存可审阅的范围卡：主体默认解释、候选标识、时间范围、研究重点、待核验假设、条件事件和阻断歧义。候选官网域名不会因模型推断而直接升级为已验证官方来源。`eag-research-run --question` 使用同一入口；只有范围卡不存在重大未决歧义时才继续采集，否则任务进入审阅状态并返回需要确认的原因。用户修改阻断字段后可用 `--scope-card` 提交确认版；控制器会重新校验未决主体和歧义，确认版范围卡与 ResearchSpec 一起进入正式任务。入口模型或规划模型连续失败时，系统保留失败输出并使用明确标记的确定性模板降级，不会把模板伪装成模型规划成功。原有 `--spec` 路径继续支持人工或回归测试冻结的 ResearchSpec。

启动本地基础设施：

```powershell
docker compose up -d
```

构建 Web 界面：

```powershell
Set-Location frontend
pnpm install --frozen-lockfile
pnpm build
```

Web 界面默认使用零网络演示数据。仅当 `VITE_RESEARCH_API_BASE_URL` 与任务 ID 均被显式配置时，才会请求研究快照并订阅 SSE。前端说明见 [`frontend/README.md`](frontend/README.md)，接口边界见 [`frontend/API_CONTRACT.md`](frontend/API_CONTRACT.md)。

更完整的产品定义、架构计划和验证记录位于 [`docs/`](docs/)；评估配置与历史结果位于 [`evals/`](evals/)。

## 项目状态

当前版本候选为 `0.2.0`，处于早期研发与验证阶段，接口和数据结构可能继续演进。版本变化见 [`CHANGELOG.md`](CHANGELOG.md)。

## 许可

闭源项目。未经授权，不得复制、分发或用于其他项目。
