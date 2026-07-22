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

## 技术栈

- Python 3.12+
- PostgreSQL
- MinIO
- SearXNG
- Docker Compose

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
eag-research-run --help
eag-report-close --help
```

启动本地基础设施：

```powershell
docker compose up -d
```

更完整的产品定义、架构计划和验证记录位于 [`docs/`](docs/)；评估配置与历史结果位于 [`evals/`](evals/)。

## 项目状态

当前版本为 `0.2.0`，处于早期研发与验证阶段，接口和数据结构可能继续演进。版本变化见 [`CHANGELOG.md`](CHANGELOG.md)。

## 许可

闭源项目。未经授权，不得复制、分发或用于其他项目。
