# Trusted Researcher EAG

Trusted Researcher 的证据获取网关（Evidence Acquisition Gateway）。项目面向可追溯、可质疑、可持续更新的研究工作流，负责公开资料采集、来源质量评估、主张提取与重校验、反方证据发现，以及研究过程治理。

## 核心能力

- 通过可替换的数据提供方获取静态网页、动态页面与文档内容
- 规范化、去重并保存证据及来源元数据
- 评估来源质量，识别来源关系与证据冲突
- 自动生成、重锚定和复核可追溯的研究主张
- 规划并执行反方证据搜索，显式暴露证据缺口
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

安装开发依赖并运行测试：

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

启动本地基础设施：

```powershell
docker compose up -d
```

更完整的产品定义、架构计划和验证记录位于 [`docs/`](docs/)；评估配置与历史结果位于 [`evals/`](evals/)。

## 项目状态

当前处于早期研发与验证阶段，接口和数据结构可能继续演进。

## 许可

闭源项目。未经授权，不得复制、分发或用于其他项目。
