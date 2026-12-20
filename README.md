# Trusted Researcher EAG

Trusted Researcher 的可审计研究平台（Evidence Acquisition Gateway）。项目把自然语言问题转成可确认的研究范围和计划，获取并保存可回放证据，持续检查覆盖缺口，再交付带 Claim–Evidence 链、任务知识库、数据版本和分析记录的验证报告。

## 核心能力

- 将问题拆解为研究维度、支持证据、反方证据、限制和变化历史查询
- 通过可替换的数据提供方获取静态/动态网页、文档、图像、压缩包、邮件和音视频
- 解析 PDF、现代/旧版 Office、ZIP/TAR/7z/RAR、EML/MBOX/MSG，并按来源语言选择 OCR
- 支持 GitHub、Hacker News、社交平台及财经、天气、体育、本地信息等专用连接器
- 支持 SSE、SZSE、BSE、HKEX、SEC、KRX、DART/OpenDART 等官方披露路径
- 规范化、去重并保存不可变原始工件、证据块、定位器及来源元数据
- 评估来源质量，识别来源关系、跨语言重复与证据冲突
- 自动生成、重锚定和复核可追溯的研究主张
- 通过动态停止门禁显式暴露覆盖缺口，避免把搜索摘要或未读取链接当作证据
- 维护任务级版本化数据集、自适应分析计划、运行账本和可重建知识 Wiki
- 记录模型用量、成本、追加式审计事件和研究过程中的治理信息
- 通过 FastAPI 提供任务、报告、证据、更新、数据、分析和 Wiki 接口
- 提供“信号棱镜”Web 任务中心；既可零网络演示，也可连接真实快照和 SSE

## 技术栈

- Python 3.12+
- FastAPI、Uvicorn
- PostgreSQL
- MinIO
- SearXNG
- Docker Compose
- React、Vite、GSAP

## 本地开发

后端使用 Python 3.12。前端按 [CI 配置](.github/workflows/ci.yml) 使用 Node.js 22 和 pnpm 11.9.0。以下 PowerShell 命令从仓库根目录执行。只看演示界面可以直接跳到前端步骤。

先创建独立环境，已有 `.env` 时保留原配置。按需填写服务密码和数据提供方密钥。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

完整文档测试需要 Poppler。确认 `pdftoppm -v` 能运行后再执行以下命令。

```powershell
python -m pip install -e ".[dev,pdf,archives,legacy]"
python -m pytest
```

音视频转写、浏览器采集和完整文档处理属于可选能力，可按需安装
`media`、`browser`、`documents` 等 extras。`Dockerfile` 已定义完整内容处理栈，
包括 ffmpeg、LibreOffice、libarchive 和多语言 Tesseract 模型。

先运行 `eag-research-intake --help` 和 `eag-research-run --help` 检查命令是否就绪。实际研究可能调用外部服务。以下演示先审阅范围卡、再执行研究的流程。替换问题、截止日期和范围卡路径。

```powershell
eag-research-intake --question "一个未经扩写的真实问题" --as-of 2026-07-22
# 用户编辑并确认 intake 输出的 scope_card 后：
eag-research-run --scope-card research-scope-card.json
eag-research-run --help
eag-report-close --help
```

`eag-research-intake` 会先生成并按任务保存可审阅的范围卡：主体默认解释、候选标识、时间范围、研究重点、待核验假设、条件事件和阻断歧义。候选官网域名不会因模型推断而直接升级为已验证官方来源。`eag-research-run --question` 使用同一入口；只有范围卡不存在重大未决歧义时才继续采集，否则任务进入审阅状态并返回需要确认的原因。用户修改阻断字段后可用 `--scope-card` 提交确认版；控制器会重新校验未决主体和歧义，确认版范围卡与 ResearchSpec 一起进入正式任务。入口模型或规划模型连续失败时，系统保留失败输出并使用明确标记的确定性模板降级，不会把模板伪装成模型规划成功。原有 `--spec` 路径继续支持人工或回归测试冻结的 ResearchSpec。

启动本地 API：

```powershell
eag-api
```

默认监听 `127.0.0.1:8000`；可通过 `TR_API_HOST` 和 `TR_API_PORT` 调整。API
支持创建/切换任务，读取快照和 SSE，并按任务读取报告、证据、审计更新、版本化数据集、
自适应分析和知识 Wiki。接口契约见
[`frontend/API_CONTRACT.md`](frontend/API_CONTRACT.md)。

启动本地基础设施：

```powershell
docker compose up -d
```

### 如何复现提交检查

[工作流](.github/workflows/ci.yml) 对拉取请求及 `main`、`agent/**`、`codex/**` 分支的推送运行三个独立任务。同一分支再次提交会取消旧任务，核对时请先匹配提交号。只需本地测试依赖，无需提供真实检索账号或提交研究任务。

| 任务 | 运行位置与检查内容 | 失败时从哪里开始 |
| --- | --- | --- |
| backend | 根目录，Python 3.12，安装开发、PDF、归档与旧格式依赖后运行 pytest | 先确认 Poppler 的 `pdftoppm` 能在当前终端执行。若报告临时目录拒绝访问，给本轮测试指定一个尚不存在的目录 |
| frontend | `frontend/`，Node.js 22、pnpm 11.9.0，严格按锁文件安装后执行构建 | 核对 Node.js 版本和当前工作目录。锁文件不一致时检查依赖声明和 `frontend/pnpm-lock.yaml` 是否一起更新 |
| compose | 根目录，`docker compose config --quiet` | 先检查变量插值和服务定义。该命令只校验配置，不启动容器，也不验证服务连通性 |

在已激活的独立环境里可按下列顺序复测。临时路径每次重新生成，避免 pytest 清理其他任务的文件。

```powershell
python -m pip install -e ".[dev,pdf,archives,legacy]"
pdftoppm -v
python -m pytest -ra --basetemp="$(Join-Path $env:TEMP ('eag-' + [guid]::NewGuid()))"
Push-Location frontend
try {
    pnpm install --frozen-lockfile && pnpm build
} finally {
    Pop-Location
}
docker compose config --quiet
```

后端为每个异步测试夹具使用独立的函数级事件循环。出现跨循环错误时，先检查异步资源是否在不同用例间复用。三个任务都成功后，仍需按实际研究场景单独核对来源、引用和报告质量。

### 启动前端演示

在仓库根目录另开终端。构建成功后运行开发服务器，打开终端输出的本机地址。

```powershell
Set-Location frontend
pnpm install --frozen-lockfile
pnpm build
pnpm dev
```

Web 界面默认使用零网络演示数据。配置 `VITE_RESEARCH_API_BASE_URL` 后可列出、
创建和切换真实任务；选定任务后读取快照、订阅 SSE，并展示报告、证据、更新、
数据工作区和分析账本。前端说明见 [`frontend/README.md`](frontend/README.md)。

更完整的产品定义、架构计划和验证记录位于 [`docs/`](docs/)；评估配置与可提交的
精选结果位于 [`evals/`](evals/)。重点实现说明：

- [`docs/TASK_DATABASE_AND_ADAPTIVE_ANALYSIS_2026-07-23.md`](docs/TASK_DATABASE_AND_ADAPTIVE_ANALYSIS_2026-07-23.md)
- [`docs/CONTENT_FORMATS_AND_TASK_WIKI_2026-07-23.md`](docs/CONTENT_FORMATS_AND_TASK_WIKI_2026-07-23.md)
- [`docs/OPENDART_AND_AUTHORIZED_SESSIONS_2026-07-23.md`](docs/OPENDART_AND_AUTHORIZED_SESSIONS_2026-07-23.md)
- [`docs/REPORT_PARALLELISM_AND_MULTI_EXCHANGE_2026-07-23.md`](docs/REPORT_PARALLELISM_AND_MULTI_EXCHANGE_2026-07-23.md)

## 项目状态

当前版本候选为 `0.2.0`，尚未正式发布。接口与数据结构可能继续演进；
远端站点可用性、授权会话和可选解析依赖均按显式能力边界处理，不会被推断为成功。
版本变化见 [`CHANGELOG.md`](CHANGELOG.md)。

## 许可

本仓库公开可读，保留所有权利。使用、复制和分发须取得授权，详见 [许可说明](LICENSE.md)。

## 开发环境补充

后端完整测试需要 Python 3.12、项目的 dev/pdf/archives/legacy 依赖以及 Poppler 的 pdftoppm 命令。运行 docs/golden 中的报告导出脚本前，请将 REPORT_SCRIPTS_DIR 设为本地 build-report 脚本目录，内含 build_portable_artifact.mjs 和 deliver_portable_artifact.mjs。
